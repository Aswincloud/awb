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
def no_tspl_env(monkeypatch):
    for k in ('TSPL_GAP', 'TSPL_DENSITY', 'TSPL_SPEED', 'TSPL_DIRECTION', 'INVOICE_BOLD'):
        monkeypatch.delenv(k, raising=False)


def test_tspl_header_defaults():
    data, n = printer.to_tspl(pdf_4x6())
    assert n == 1
    assert header(data) == ['SIZE 101.6 mm,152.4 mm', 'GAP 3 mm,0 mm', 'DIRECTION 1,0', 'REFERENCE 0,0',
                            'DENSITY 8', 'SPEED 4']


def test_tspl_header_env_overrides(monkeypatch):
    monkeypatch.setenv('TSPL_GAP', '0,0')
    monkeypatch.setenv('TSPL_DENSITY', '12')
    monkeypatch.setenv('TSPL_SPEED', '2')
    monkeypatch.setenv('TSPL_DIRECTION', '0')
    data, _ = printer.to_tspl(pdf_4x6())
    assert header(data) == ['SIZE 101.6 mm,152.4 mm', 'GAP 0,0', 'DIRECTION 0,0', 'REFERENCE 0,0',
                            'DENSITY 12', 'SPEED 2']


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
    (0x0406, 'printer queue not found on the Pi'),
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
    with pytest.raises(RuntimeError, match='cannot reach the print server on the Pi'):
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
