import json
import os
"""app/printer.py: 4x6 PDF -> TSPL, and the IPP Print-Job sent to CUPS (fake server only)."""
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fitz
import pytest

import printer


def pdf_4x6(n=1, black=()):
    """n blank 4x6 pages; pages listed in `black` get a big black box."""
    doc = fitz.open()
    for i in range(n):
        p = doc.new_page(width=288, height=432)
        if i in black:
            p.draw_rect(fitz.Rect(20, 20, 268, 412), color=(0, 0, 0), fill=(0, 0, 0))
    return doc.tobytes()


def header(data):
    return data.split(b'CLS\r\n')[0].decode().split('\r\n')[:-1]


def bitmaps(data):
    """[(width_bytes, height, bits)] for every BITMAP command."""
    out, i = [], 0
    while (i := data.find(b'BITMAP 0,0,', i)) >= 0:
        j = data.index(b',0,', i + 11)
        wb, h = map(int, data[i + 11:j].split(b','))
        bits = data[j + 3:j + 3 + wb * h]
        assert data[j + 3 + wb * h:].startswith(b'\r\nPRINT 1,1\r\n')
        out.append((wb, h, bits))
        i = j
    return out


@pytest.fixture(autouse=True)
def not_busy(monkeypatch):
    monkeypatch.setattr(printer, '_busy_until', 0.0)


@pytest.fixture(autouse=True)
def no_tspl_env(monkeypatch):
    for k in ('TSPL_GAP', 'TSPL_DENSITY', 'TSPL_SPEED', 'TSPL_DIRECTION', 'INVOICE_BOLD'):
        monkeypatch.delenv(k, raising=False)


def test_tspl_header_defaults():
    data, n = printer.to_tspl(pdf_4x6())
    assert n == 1
    assert header(data) == ['SIZE 101.6 mm,152.4 mm', 'GAP 3 mm,0 mm', 'DIRECTION 1,0', 'REFERENCE 0,0',
                            'DENSITY 12', 'SPEED 2']


def test_tspl_header_env_overrides(monkeypatch):
    monkeypatch.setenv('TSPL_GAP', '0,0')
    monkeypatch.setenv('TSPL_DENSITY', '9')
    monkeypatch.setenv('TSPL_SPEED', '3')
    monkeypatch.setenv('TSPL_DIRECTION', '0')
    data, _ = printer.to_tspl(pdf_4x6())
    assert header(data) == ['SIZE 101.6 mm,152.4 mm', 'GAP 0,0', 'DIRECTION 0,0', 'REFERENCE 0,0',
                            'DENSITY 9', 'SPEED 3']


def test_4x6_page_is_812x1218_dots():
    data, _ = printer.to_tspl(pdf_4x6(black={0}))
    [(wb, h, bits)] = bitmaps(data)
    assert (wb, h) == (102, 1218)  # 812 dots wide -> 102 bytes
    assert len(bits) == 102 * 1218
    assert b'\x00' in bits and b'\xff' in bits  # black (0 bits) and white (1 bits)


def test_blank_page_is_all_white():
    wb, h, bits = printer._page_bitmap(fitz.open(stream=pdf_4x6(), filetype='pdf')[0])
    assert (wb, h) == (102, 1218) and set(bits) == {0xFF}


def test_pages_selection():
    pdf = pdf_4x6(3, black={1})
    data, n = printer.to_tspl(pdf)
    assert n == 3 and data.count(b'CLS\r\n') == 3 and data.count(b'PRINT 1,1') == 3
    data, n = printer.to_tspl(pdf, [0, 2])
    assert n == 2 and data.count(b'CLS\r\n') == 2
    assert all(set(bits) == {0xFF} for _, _, bits in bitmaps(data))  # the black page 1 was skipped
    data, n = printer.to_tspl(pdf, [1])
    assert n == 1 and b'\x00' in bitmaps(data)[0][2]
    data, n = printer.to_tspl(pdf, [])
    assert n == 0 and b'CLS' not in data and data.startswith(b'SIZE ')


# ---------- send() against a local fake IPP server ----------

def ipp_response(status, job_id=None):
    def attr(tag, name, value):
        return struct.pack('>BH', tag, len(name)) + name + struct.pack('>H', len(value)) + value
    body = struct.pack('>HHI', 0x0200, status, 1) + b'\x01'
    body += attr(0x47, b'attributes-charset', b'utf-8') + attr(0x48, b'attributes-natural-language', b'en')
    if job_id is not None:
        body += b'\x02' + attr(0x45, b'job-uri', b'ipp://localhost/jobs/%d' % job_id)
        body += attr(0x21, b'job-id', struct.pack('>i', job_id))
    return body + b'\x03'


@pytest.fixture
def ipp():
    """A fake CUPS on 127.0.0.1. Set .reply; requests land in .requests."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers['Content-Length']))
            srv.requests.append((self.path, self.headers['Content-Type'], body))
            self.send_response(200)
            self.send_header('Content-Type', 'application/ipp')
            self.send_header('Content-Length', str(len(srv.reply)))
            self.end_headers()
            self.wfile.write(srv.reply)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    srv.requests, srv.reply = [], ipp_response(0)
    srv.uri = f'ipp://127.0.0.1:{srv.server_address[1]}/printers/helett'
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def test_send_success_returns_job_id(ipp):
    ipp.reply = ipp_response(0, job_id=42)
    assert printer.send(b'TSPLDATA', job_name='labels-x.pdf', uri=ipp.uri) == 42
    [(path, ctype, body)] = ipp.requests
    assert path == '/printers/helett' and ctype == 'application/ipp'
    assert struct.unpack('>HHI', body[:8]) == (0x0200, 0x0002, 1)  # IPP 2.0 Print-Job
    for v in (b'printer-uri', ipp.uri.encode(), b'labels-x.pdf', b'application/vnd.cups-raw'):
        assert v in body
    assert body.endswith(b'\x03TSPLDATA')


def test_send_success_without_job_id(ipp):
    assert printer.send(b'x', uri=ipp.uri) is None


@pytest.mark.parametrize('status, msg', [
    (0x0406, 'printer queue not found on the print server'),
    (0x0507, 'printer not accepting jobs'),
    (0x0400, 'IPP status 0x0400'),
])
def test_send_ipp_errors(ipp, status, msg):
    ipp.reply = ipp_response(status)
    with pytest.raises(RuntimeError, match=msg):
        printer.send(b'x', uri=ipp.uri)


def test_send_unreachable():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens here now
    with pytest.raises(RuntimeError, match='cannot reach the print server'):
        printer.send(b'x', uri=f'ipp://127.0.0.1:{port}/printers/helett')


def text_and_qr_page():
    """4x6 page with small text and a QR-like checkerboard image."""
    from PIL import Image
    import io
    doc = fitz.open()
    p = doc.new_page(width=288, height=432)
    for k in range(10):
        p.insert_text((10, 20 + k * 12), 'Gingerbread House 0123456789 HSN:39264049', fontsize=6)
    im = Image.new('1', (40, 40), 1)
    for x in range(40):
        for y in range(40):
            if (x // 2 + y // 2) % 2:
                im.putpixel((x, y), 0)
    b = io.BytesIO()
    im.save(b, 'PNG')
    p.insert_image(fitz.Rect(10, 200, 50, 240), stream=b.getvalue())
    return doc


def black(im, box):
    return im.crop(box).histogram()[0]


@pytest.mark.parametrize('level', [1, 2])
def test_bold_thickens_text_but_not_images(level):
    page = text_and_qr_page()[0]
    plain, bold = printer.render(page, 0), printer.render(page, level)
    k = 203 / 72
    text, img = (0, 0, 812, int(150 * k)), (int(10 * k), int(200 * k), int(50 * k), int(240 * k))
    assert black(bold, text) > black(plain, text) * 1.15
    assert list(bold.crop(img).getdata()) == list(plain.crop(img).getdata())


def test_bold_only_on_requested_pages(monkeypatch):
    doc = text_and_qr_page()
    doc.insert_pdf(text_and_qr_page())
    data, _ = printer.to_tspl(doc.tobytes(), bold_pages={1})
    (_, _, a), (_, _, b) = bitmaps(data)
    zeros = lambda bits: sum(8 - bin(x).count('1') for x in bits)
    assert zeros(b) > zeros(a)
    monkeypatch.setenv('INVOICE_BOLD', '0')
    data, _ = printer.to_tspl(doc.tobytes(), bold_pages={1})
    (_, _, a), (_, _, b) = bitmaps(data)
    assert a == b


def barcode_page(text='59311232054665'):
    """4x6 page with a 1-px-per-module Code128 picture stretched non-integer (like Flipkart's):
    once vertical (rotated), once horizontal, plus a non-barcode picture."""
    import io
    import zxingcpp
    from PIL import Image
    z = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.Code128).to_image(size_hint=0)
    mv = memoryview(z)
    im = Image.frombytes('L', (mv.shape[1], mv.shape[0]), mv.tobytes()).resize((mv.shape[1] * 3 // 2, 30), Image.NEAREST)
    png = lambda i: (lambda b: (i.save(b, 'PNG'), b.getvalue())[1])(io.BytesIO())
    doc = fitz.open()
    p = doc.new_page(width=288, height=432)
    p.insert_image(fitz.Rect(41, 66, 74, 235), stream=png(im.rotate(90, expand=True)))
    p.insert_image(fitz.Rect(23, 385, 202, 412), stream=png(im))
    p.insert_image(fitz.Rect(150, 60, 270, 120), stream=png(Image.radial_gradient('L').resize((120, 60))))
    return doc, text


def runs(line):
    out, n = [], 1
    for a, b in zip(line, line[1:]):
        if a == b:
            n += 1
        else:
            out.append((a, n))
            n = 1
    if line:
        out.append((line[-1], n))
    return out


def test_barcode_pictures_redrawn_on_whole_dots():
    import zxingcpp
    doc, text = barcode_page()
    code128 = lambda img: sorted((b.text, b.orientation) for b in zxingcpp.read_barcodes(img)
                                 if b.format == zxingcpp.BarcodeFormat.Code128)
    from PIL import Image
    pix = doc[0].get_pixmap(dpi=600, colorspace=fitz.csGRAY)
    source = code128(Image.frombytes('L', (pix.width, pix.height), pix.samples))
    im = printer.render(doc[0]).convert('L')
    assert code128(im) == source and len(source) == 2  # same values, same reading direction
    k = 203 / 72
    # vertical: whole-dot modules of m dots, each bar shaved by 1 dot for heat bleed:
    # bars are j*m - 1 dots and gaps j*m + 1
    import math
    col = [im.getpixel((int(57 * k), y)) for y in range(int(66 * k), int(235 * k))]
    unshaved = [n + 1 if v == 0 else n - 1 for v, n in runs(col)[1:-1]]
    m = math.gcd(*unshaved)
    assert m >= 3 and len(unshaved) > 20
    # horizontal: exact multiples of the module, no shave
    row = [im.getpixel((x, int(398 * k))) for x in range(int(23 * k), int(202 * k))]
    widths = {n for _, n in runs(row)[1:-1]}
    m = min(widths)
    assert m >= 3 and all(w % m == 0 for w in widths)


def test_non_barcode_pictures_untouched(monkeypatch):
    doc, _ = barcode_page()
    page = doc[0]
    k = 203 / 72
    box = (int(150 * k), int(60 * k), int(270 * k), int(120 * k))
    redrawn = printer.render(page).crop(box)
    monkeypatch.setattr(printer, '_crisp_barcodes', lambda page, im: None)
    assert list(redrawn.getdata()) == list(printer.render(page).crop(box).getdata())


def _barcode_png(text, caption=False):
    import io
    import zxingcpp
    from PIL import Image, ImageDraw
    z = zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.Code128).to_image(size_hint=0)
    mv = memoryview(z)
    im = Image.frombytes('L', (mv.shape[1], mv.shape[0]), mv.tobytes()).resize((mv.shape[1] * 3 // 2, 30), Image.NEAREST)
    if caption:  # human-readable line under the bars, inside the same picture
        c = Image.new('L', (im.width, 44), 255)
        c.paste(im, (0, 0))
        ImageDraw.Draw(c).text((40, 32), text, fill=0)
        im = c
    b = io.BytesIO()
    im.save(b, 'PNG')
    return b.getvalue()


def test_barcode_picture_with_caption_keeps_caption(monkeypatch):
    """Bars get redrawn; the caption (and a ruled line) below them in the same picture is kept."""
    import zxingcpp
    doc = fitz.open()
    p = doc.new_page(width=288, height=432)
    p.insert_image(fitz.Rect(23, 300, 202, 340), stream=_barcode_png('59311232054665', caption=True))
    p.draw_line((23, 339), (202, 339), width=1.5)
    redrawn = printer.render(p)
    monkeypatch.setattr(printer, '_crisp_barcodes', lambda page, im: None)
    plain = printer.render(p)
    k = 203 / 72
    below = (0, int(330 * k), 812, int(345 * k))  # caption + line
    assert list(redrawn.crop(below).getdata()) == list(plain.crop(below).getdata())
    assert redrawn.crop((0, 0, 812, int(328 * k))).tobytes() != plain.crop((0, 0, 812, int(328 * k))).tobytes()
    assert [b.text for b in zxingcpp.read_barcodes(redrawn.convert('L'))] == ['59311232054665']
    widths = {n for _, n in runs([redrawn.convert('L').getpixel((x, int(310 * k))) for x in range(812)])[1:-1]}
    assert all(w % min(widths) == 0 for w in widths)


def test_barcode_picture_with_text_over_it_untouched(monkeypatch):
    doc = fitz.open()
    p = doc.new_page(width=288, height=432)
    p.insert_image(fitz.Rect(23, 300, 202, 327), stream=_barcode_png('59311232054665'))
    p.insert_text((60, 315), 'OVERLAY', fontsize=9)
    redrawn = printer.render(p)
    monkeypatch.setattr(printer, '_crisp_barcodes', lambda page, im: None)
    assert list(redrawn.getdata()) == list(printer.render(p).getdata())


def test_redraw_rejected_if_payload_identity_differs(monkeypatch):
    """Verification compares bytes/symbology too, not just text: a mismatch restores the original."""
    import zxingcpp
    doc, _ = barcode_page()
    real = zxingcpp.read_barcodes
    calls = []

    def fake(img, *a, **kw):
        res = real(img, *a, **kw)
        calls.append(1)
        if len(calls) % 2 == 0:  # the verification read after each redraw
            return [type('B', (), {'text': r.text, 'bytes': r.bytes + b'!', 'symbology_identifier': r.symbology_identifier,
                                   'content_type': r.content_type})() for r in res]
        return res
    monkeypatch.setattr(zxingcpp, 'read_barcodes', fake)
    redrawn = printer.render(doc[0])
    monkeypatch.setattr(printer, '_crisp_barcodes', lambda page, im: None)
    assert list(redrawn.getdata()) == list(printer.render(doc[0]).getdata())


def label_picture_page(shift=0.0):
    """Amazon-style page: one 1216x1824 (304 dpi) black/white picture covering the 4x6 page,
    with thin 1-px lines that a straight 203 dpi render would fatten or drop."""
    import io
    from PIL import Image, ImageDraw
    pic = Image.new('1', (1216, 1824), 1)
    d = ImageDraw.Draw(pic)
    for i in range(40):
        d.line((100, 200 + i * 9, 1100, 200 + i * 9), fill=0, width=1 + i % 3)
    d.rectangle((300, 900, 900, 1500), fill=0)
    b = io.BytesIO()
    pic.save(b, 'PNG')
    doc = fitz.open()
    p = doc.new_page(width=288, height=432)
    p.insert_image(fitz.Rect(0, shift, 288, 432 + shift), stream=b.getvalue())
    return doc, pic


@pytest.mark.parametrize('shift', [0.0, 3.9])
def test_label_picture_majority_downsample(shift):
    from PIL import Image
    doc, pic = label_picture_page(shift)
    out = printer.render(doc[0]).convert('L')
    z = 1216 / 288
    pix = doc[0].get_pixmap(matrix=fitz.Matrix(z, z), colorspace=fitz.csGRAY, alpha=False)
    hi = Image.frombytes('L', (pix.width, pix.height), pix.samples).point(lambda v: 255 if v > 127 else 0)
    want = hi.resize(out.size, Image.BOX).point(lambda v: 255 if v > 127 else 0)
    k = 203 / 72
    top = int(shift * k) + 1
    assert out.crop((0, top, 812, 1218)).tobytes() == want.crop((0, top, 812, 1218)).tobytes()


def test_low_res_full_page_picture_left_to_plain_render(monkeypatch):
    """A full-page picture no sharper than the printer is rendered the normal way."""
    import io
    from PIL import Image
    b = io.BytesIO()
    Image.new('L', (600, 900), 200).save(b, 'PNG')
    doc = fitz.open()
    p = doc.new_page(width=288, height=432)
    p.insert_image(p.rect, stream=b.getvalue())
    out = printer.render(p)
    monkeypatch.setattr(printer, '_label_picture', lambda page, im: None)
    assert out.tobytes() == printer.render(p).tobytes()


def test_grey_full_page_picture_left_to_plain_render(monkeypatch):
    """A sharp but greyscale scan keeps the normal render: grey-140 text must stay black."""
    import io
    from PIL import Image, ImageDraw
    pic = Image.new('L', (1216, 1824), 255)
    ImageDraw.Draw(pic).rectangle((200, 300, 1000, 700), fill=140)
    b = io.BytesIO()
    pic.save(b, 'PNG')
    doc = fitz.open()
    p = doc.new_page(width=288, height=432)
    p.insert_image(p.rect, stream=b.getvalue())
    out = printer.render(p)
    assert out.crop((100, 120, 300, 220)).histogram()[0] > 0  # still printed black
    monkeypatch.setattr(printer, '_label_picture', lambda page, im: None)
    assert out.tobytes() == printer.render(p).tobytes()


def test_huge_label_picture_not_rendered_natively(monkeypatch):
    import io
    from PIL import Image
    b = io.BytesIO()
    Image.new('1', (1216, 1824), 1).save(b, 'PNG')
    doc = fitz.open()
    p = doc.new_page(width=288, height=432)
    p.insert_image(p.rect, stream=b.getvalue())
    monkeypatch.setattr(printer, 'MAX_OVERSAMPLE', 1.3)  # 1216 px is ~1.5x the printer: over the cap
    calls = []
    real = printer._gray
    monkeypatch.setattr(printer, '_gray', lambda page, scale=1: calls.append(scale) or real(page, scale))
    printer.render(p)
    assert calls == [1]  # only the normal 203 dpi render


# ---- direct USB device (printer plugged into this machine) ----

@pytest.mark.parametrize('uri', ['file:///dev/usb/lp0', '/dev/usb/lp0'])
def test_device_path_detection(uri):
    assert printer._device_path(uri) == '/dev/usb/lp0'


def test_device_path_not_for_ipp():
    assert printer._device_path('ipp://192.168.0.44:631/printers/helett') is None


def test_send_to_device_writes_raw_bytes(tmp_path):
    dev = tmp_path / 'lp0'
    dev.write_bytes(b'')
    data = b'SIZE 101.6 mm,152.4 mm\r\n' + bytes(range(256)) * 50
    assert printer.send(data, uri=f'file://{dev}') is None
    assert dev.read_bytes() == data


def test_send_to_missing_device(tmp_path):
    with pytest.raises(RuntimeError, match='printer not connected'):
        printer.send(b'x', uri=f"file://{tmp_path / 'nope'}")


def test_send_to_device_without_permission(tmp_path):
    dev = tmp_path / 'lp0'
    dev.write_bytes(b'')
    dev.chmod(0o400)
    if os.access(dev, os.W_OK):
        pytest.skip('running as root: permissions are not enforced')
    with pytest.raises(RuntimeError, match='no permission'):
        printer.send(b'x', uri=f'file://{dev}')


@pytest.mark.parametrize('uri,path', [
    ('file://localhost/dev/usb/lp0', '/dev/usb/lp0'),
    ('file:///dev/usb/my%20printer', '/dev/usb/my printer'),
])
def test_device_path_parses_file_uris(uri, path):
    assert printer._device_path(uri) == path


@pytest.mark.parametrize('uri', ['file://otherhost/dev/usb/lp0', 'http://x/dev/usb/lp0', 'file://'])
def test_device_path_rejects_other_uris(uri):
    assert printer._device_path(uri) is None


def test_send_to_device_that_stops_accepting(tmp_path):
    # A printer out of labels stops taking data. Give up at the deadline AND stop
    # writing: nothing more may arrive afterwards (a late print would duplicate labels).
    fifo = tmp_path / 'stuck'
    os.mkfifo(fifo)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)  # a reader that never drains
    try:
        data = b'x' * (4 * 1024 * 1024)  # far more than the pipe buffer
        with pytest.raises(RuntimeError, match=r'printer not responding.*partly printed label'):
            printer._send_device(data, str(fifo), timeout=0.5)
        got = 0
        while True:
            try:
                chunk = os.read(reader, 1 << 16)
            except BlockingIOError:
                break
            if not chunk:
                break
            got += len(chunk)
        assert 0 < got < len(data)
        import time as _t; _t.sleep(0.3)
        assert os.read(reader, 1 << 16) == b''  # writer closed: nothing more is coming
    finally:
        os.close(reader)


def test_send_to_fifo_without_reader_is_not_connected(tmp_path):
    fifo = tmp_path / 'nobody'
    os.mkfifo(fifo)
    with pytest.raises(RuntimeError, match='printer not connected'):
        printer._send_device(b'x', str(fifo), timeout=0.5)


# ---- USB printer bridge (unix:// socket) against a fake bridge ----

@pytest.fixture
def fake_bridge(tmp_path):
    """A canned bridge on a Unix socket in tmp. Set .reply (bytes); requests land in .got."""
    path = str(tmp_path / 'print.sock')
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen()
    state = type('B', (), {'uri': f'unix://{path}', 'path': path, 'got': [],
                           'reply': b'{"ok": true, "bytes": 0}\n', 'delay': 0})()

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            with c:
                buf = b''
                while b'\n' not in buf:
                    buf += c.recv(4096)
                head, rest = buf.split(b'\n', 1)
                req = json.loads(head)
                while len(rest) < req.get('bytes', 0):
                    rest += c.recv(1 << 16)
                state.got.append((req, rest))
                import time as _t
                _t.sleep(state.delay)
                reply = state.reply.pop(0) if isinstance(state.reply, list) else state.reply
                try:
                    c.sendall(reply)
                except OSError:
                    pass
    threading.Thread(target=serve, daemon=True).start()
    yield state
    srv.close()


def test_bridge_uri_detection():
    assert printer._bridge_path('unix:///run/awb-printer/print.sock') == '/run/awb-printer/print.sock'
    assert printer._bridge_path('ipp://192.168.0.44:631/printers/helett') is None
    assert printer._bridge_path('file:///dev/usb/lp0') is None
    assert printer._device_path('unix:///run/awb-printer/print.sock') is None


def test_send_via_bridge(fake_bridge):
    data = b'SIZE 101.6 mm\r\n' + bytes(range(256)) * 1000
    assert printer.send(data, uri=fake_bridge.uri) is None
    assert fake_bridge.got == [({'op': 'print', 'bytes': len(data)}, data)]


def test_send_via_bridge_error_passthrough(fake_bridge):
    fake_bridge.reply = b'{"ok": false, "error": "printer head is open; nothing was printed", "sent": 0}\n'
    with pytest.raises(RuntimeError, match='^printer head is open; nothing was printed$'):
        printer.send(b'x', uri=fake_bridge.uri)


def test_bridge_status(fake_bridge):
    fake_bridge.reply = b'{"ok": true, "ready": false, "printing": false, "code": 4, "message": "out of labels"}\n'
    assert printer.status(fake_bridge.uri) == {'ready': False, 'printing': False, 'message': 'out of labels'}
    assert fake_bridge.got == [({'op': 'status'}, b'')]
    fake_bridge.reply = b'{"ok": false, "error": "printer not connected"}\n'
    with pytest.raises(RuntimeError, match='^printer not connected$'):
        printer.status(fake_bridge.uri)


def test_status_unknown_without_bridge():
    assert printer.status('ipp://127.0.0.1:9/printers/none') is None
    assert printer.status('file:///dev/usb/lp0') is None


def test_bridge_not_running(tmp_path):
    with pytest.raises(RuntimeError, match='^printer bridge not running$'):
        printer.send(b'x', uri=f"unix://{tmp_path / 'nope.sock'}")
    stale = tmp_path / 'stale.sock'  # socket file left behind by a dead bridge
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(stale))
    s.close()
    with pytest.raises(RuntimeError, match='^printer bridge not running$'):
        printer.status(f'unix://{stale}')


def test_bridge_no_answer(fake_bridge):
    fake_bridge.reply = b''  # bridge died mid-job
    with pytest.raises(RuntimeError, match='gave no answer.*check whether the labels printed'):
        printer.send(b'x', uri=fake_bridge.uri)


def test_bridge_answer_timeout(fake_bridge, monkeypatch):
    fake_bridge.delay = 1
    with pytest.raises(RuntimeError, match='did not answer in time'):
        printer._bridge(fake_bridge.path, {'op': 'print', 'bytes': 1}, b'x', timeout=0.2)


def test_bridge_timeout_above_bridge_deadline():
    import printer_bridge
    assert printer.BRIDGE_TIMEOUT > printer_bridge.DEADLINE + printer_bridge.LOCK_WAIT + 2 * printer_bridge.STATUS_TIMEOUT


SILENT = b'{"ok": false, "error": "printer did not answer the status check (switched off or busy?)", "sent": 0}\n'
TSPL2 = b'SIZE 101.6 mm,152.4 mm\r\nSPEED 2\r\nCLS\r\nBITMAP 0,0,1,1,0,x\r\nPRINT 1,1\r\nCLS\r\nBITMAP 0,0,1,1,0,y\r\nPRINT 1,1\r\n'


def test_print_seconds_estimate():
    assert printer._print_seconds(TSPL2) == pytest.approx(2 * 6.2 / 2)
    assert printer._print_seconds(b'SPEED 4\r\nCLS\r\nPRINT 1,1\r\n') == pytest.approx(6.2 / 4)


def test_status_silent_right_after_print_is_printing(fake_bridge):
    printer.send(TSPL2, uri=fake_bridge.uri)
    assert printer._busy()
    fake_bridge.reply = SILENT
    assert printer.status(fake_bridge.uri) == {'ready': True, 'printing': True, 'message': 'printing'}


def test_status_silent_when_idle_is_an_error(fake_bridge):
    fake_bridge.reply = SILENT
    with pytest.raises(RuntimeError, match='did not answer the status check'):
        printer.status(fake_bridge.uri)


def test_print_while_previous_labels_still_printing_is_retried(fake_bridge, monkeypatch):
    monkeypatch.setattr(printer, 'BUSY_RETRY_EVERY', 0.01)
    printer.send(TSPL2, uri=fake_bridge.uri)
    fake_bridge.reply = [SILENT, SILENT, b'{"ok": true, "bytes": 1}\n']
    assert printer.send(b'x', uri=fake_bridge.uri) is None
    assert [r for r, _ in fake_bridge.got].count({'op': 'print', 'bytes': 1}) == 3


def test_print_silent_when_idle_fails_at_once(fake_bridge):
    fake_bridge.reply = [SILENT, b'{"ok": true, "bytes": 1}\n']
    with pytest.raises(RuntimeError, match='did not answer the status check'):
        printer.send(b'x', uri=fake_bridge.uri)
    assert len(fake_bridge.got) == 1


def test_retry_stops_when_busy_window_ends(fake_bridge, monkeypatch):
    import time
    monkeypatch.setattr(printer, 'BUSY_RETRY_EVERY', 0.01)
    monkeypatch.setattr(printer, '_busy_until', time.monotonic() + 0.2)
    fake_bridge.reply = SILENT
    with pytest.raises(RuntimeError, match='did not answer the status check'):
        printer.send(b'x', uri=fake_bridge.uri)
    assert 1 < len(fake_bridge.got) < 100


def test_other_bridge_errors_not_retried_while_busy(fake_bridge):
    printer.send(TSPL2, uri=fake_bridge.uri)
    fake_bridge.reply = [b'{"ok": false, "error": "out of labels; nothing was printed", "sent": 0}\n']
    with pytest.raises(RuntimeError, match='out of labels'):
        printer.send(b'x', uri=fake_bridge.uri)
