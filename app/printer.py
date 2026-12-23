"""Print a 4x6 PDF on the thermal label printer (Helett H30C Lite, 203 dpi, TSPL).

The printer hangs off the Raspberry Pi's USB; CUPS there has a *raw* queue for it,
so this module renders each page to 1-bit at 203 dpi itself, wraps it in TSPL
and hands the bytes to CUPS over IPP (no printer driver anywhere).

Env (all optional):
  PRINTER_URI    where to send the job:
                   unix:///run/awb-printer/print.sock: the root USB printer bridge (bridge/),
                                        which owns the USB device; awb itself stays non-root
                   file:///dev/usb/lp0  (or /dev/usb/lp0): the printer's USB device,
                                        raw TSPL written directly (no CUPS needed)
                   ipp://host:631/printers/<queue>: a raw CUPS queue on another machine
  TSPL_GAP       "3 mm,0 mm"   gap between die-cut labels ("0,0" for continuous)
  TSPL_DENSITY   12            darkness 0-15 (12 + speed 2 picked on paper over the old 8 / 4)
  TSPL_SPEED     2             inches/s; slower = darker, sharper strokes (about 2x print time of speed 4)
  TSPL_DIRECTION 1             1 or 0: flips the print 180° if labels come out upside down
  INVOICE_BOLD   1             invoice text weight: 0 = plain, 1 = slightly bolder (picked on paper), 2 = bold.
  (Amazon labels, one ~304 dpi picture, are downsampled by majority per dot instead; see _label_picture.)
                 A4 invoices are shrunk ~50% onto 4x6, so their small text ends up 1 dot thick,
                 which thermal heads print faint/broken. Labels are always plain (barcode bar
                 widths must not change).
"""
import errno, json, os, re, select, socket, struct, time, urllib.parse, urllib.request
import fitz

DPI = 203
MAX_OVERSAMPLE = 4  # native-resolution label pictures up to 4x the printer's dots (~16M px for 4x6)
URI = os.environ.get('PRINTER_URI', 'ipp://192.168.0.44:631/printers/helett')


def _gray(page, scale=1):
    from PIL import Image
    z = DPI / 72 * scale
    pix = page.get_pixmap(matrix=fitz.Matrix(z, z), colorspace=fitz.csGRAY, alpha=False)
    return Image.frombytes('L', (pix.width, pix.height), pix.samples)


def render(page, bold=0):
    """Page -> 1-bit PIL image at 203 dpi (black = 0).
    Hard thresholds, never dithering, so text and bars stay solid and light grey
    table shading stays white."""
    from PIL import Image, ImageFilter
    size = (round(page.rect.width / 72 * DPI), round(page.rect.height / 72 * DPI))
    if bold == 1:   # 3x supersample, average down, dark-biased cut: strokes ~1.5 dots
        im = _gray(page, 3).point(lambda v: 255 if v > 170 else 0).resize(size, Image.BOX)
        im = im.point(lambda v: 255 if v > 200 else 0)
    elif bold >= 2:  # 2x supersample, grow strokes by one sub-pixel: strokes >= 2 dots
        im = _gray(page, 2).point(lambda v: 255 if v > 160 else 0)
        im = im.filter(ImageFilter.MinFilter(3)).resize(size, Image.NEAREST)
    else:
        im = _gray(page).point(lambda v: 255 if v > 160 else 0)
        _label_picture(page, im)
        _crisp_barcodes(page, im)
    if bold:
        # Keep pictures (GST QR code, logo, signature) plain: thickening fills in QR modules.
        plain = render(page, 0).convert('L')
        k = DPI / 72
        for info in page.get_image_info():
            x0, y0, x1, y1 = info['bbox']
            box = (max(0, int(x0 * k)), max(0, int(y0 * k)), min(size[0], int(x1 * k) + 1), min(size[1], int(y1 * k) + 1))
            if box[2] > box[0] and box[3] > box[1]:
                im.paste(plain.crop(box), box[:2])
    return im.convert('1', dither=Image.Dither.NONE)


def _label_picture(page, im):
    """Amazon's label is one ~304 dpi black/white picture covering the page. Rendering it straight
    at 203 dpi and cutting at 160 fattens strokes and fills small text in ("DELIVERY" -> "DEUVERY").
    Instead render it at its own resolution and give each printer dot the majority colour of the
    picture pixels under it (picked over bolder cuts on a printed comparison)."""
    from PIL import Image
    area = page.rect.width * page.rect.height
    for info in page.get_image_info():
        r = fitz.Rect(info['bbox']) & page.rect
        if r.is_empty or r.width * r.height < 0.8 * area:
            continue
        if info.get('bpc') != 1:
            continue  # only true black/white pictures; grey scans keep the normal (darker) cut
        full = fitz.Rect(info['bbox'])  # unclipped: a picture running off the page keeps its scale
        native = max(info['width'], info['height']) / max(full.width, full.height)  # picture px per pt
        if native <= DPI / 72 * 1.2:
            continue  # not sharper than the printer: nothing to gain
        if native > DPI / 72 * MAX_OVERSAMPLE:
            continue  # absurdly large picture: don't allocate a huge raster, keep the normal render
        # Snap so the page renders to whole picture pixels (bbox is often 431.99.. not 432 pt;
        # an off-by-one render size would resample every pixel).
        native = round(page.rect.width * native) / page.rect.width
        hi = _gray(page, native / (DPI / 72)).point(lambda v: 255 if v > 127 else 0)
        fine = hi.resize(im.size, Image.BOX).point(lambda v: 255 if v > 127 else 0)
        box = (int(r.x0 * DPI / 72), int(r.y0 * DPI / 72),
               min(im.width, round(r.x1 * DPI / 72)), min(im.height, round(r.y1 * DPI / 72)))
        im.paste(fine.crop(box), box[:2])
        return


def _crisp_barcodes(page, im):
    """Redraw 1D barcodes that are embedded as small pictures (Flipkart's AWB barcodes) so
    every module is a whole number of dots.

    Scaling a ~200 px barcode picture onto ~480 dots gives 2.4 dots per module, i.e. bars and
    gaps randomly 2 or 3 dots wide. Phones cope; courier scanners often don't, especially for a
    vertical barcode, whose bars run along the print head where heat bleed closes the 2-dot
    gaps. So: decode the picture, re-encode the same value, draw it with integer module width
    inside the same box, and for vertical barcodes shave 1 dot off each bar to offset the bleed.
    Anything that doesn't decode cleanly, or doesn't re-verify afterwards, is left untouched."""
    import zxingcpp
    from PIL import Image, ImageDraw
    k, hi = DPI / 72, 600
    draw = ImageDraw.Draw(im)
    for info in page.get_image_info():
        r = fitz.Rect(info['bbox']) & page.rect
        if r.is_empty or max(r.width, r.height) < 2.5 * min(r.width, r.height):
            continue  # barcodes are long and thin; skip photos, QR/DataMatrix, whole-label images
        pix = page.get_pixmap(clip=r, dpi=hi, colorspace=fitz.csGRAY, alpha=False)
        g = Image.frombytes('L', (pix.width, pix.height), pix.samples)
        found = zxingcpp.read_barcodes(g, formats=zxingcpp.BarcodeFormat.LinearCodes)
        if len(found) != 1:
            continue
        b = found[0]
        if b.content_type != zxingcpp.ContentType.Text:
            continue  # GS1 / binary payloads: plain re-encoding could change their meaning
        try:
            sym = memoryview(zxingcpp.create_barcode(b.text, b.format).to_image(size_hint=0, with_quiet_zones=False))
        except Exception:
            continue
        pattern = [v < 128 for v in sym.tobytes()[:sym.shape[1]]]  # one entry per module, True = bar
        # Work with the bars as vertical stripes; "rows" are lines across the bars.
        vertical = abs(b.orientation) % 180 == 90  # bars run across the page
        G = g.transpose(Image.Transpose.ROTATE_90) if vertical else g
        B = G.point(lambda v: 255 if v < 128 else 0)  # 255 = dark
        W, H = B.size
        band = _bar_band(list(B.resize((1, H), Image.BOX).getdata()))
        if band is None:
            continue  # text or other marks run into the bars: leave the picture alone
        ya, yb = band
        cols = list(B.crop((0, ya, W, yb)).resize((W, 1), Image.BOX).getdata())
        if sum(3 < v < 252 for v in cols) > 0.01 * W:
            continue  # something besides bars and blank quiet zone in the bar band
        dark = [x for x, v in enumerate(cols) if v >= 128]
        xa, xb = dark[0], dark[-1] + 1
        # back to picture px (undo the rotation), then to printer dots on the page
        if vertical:
            gx0, gx1, gy0, gy1, ax0, ax1 = g.width - yb, g.width - ya, xa, xb, 0, g.height
        else:
            gx0, gx1, gy0, gy1, ax0, ax1 = xa, xb, ya, yb, 0, g.width
        # pixmap px -> page dots; get_pixmap rounds the clip, so go from the pixmap's own origin
        dx = lambda px: round((pix.x + px) * DPI / hi)
        dy = lambda px: round((pix.y + px) * DPI / hi)
        x0, x1, y0, y1 = dx(gx0), dx(gx1), dy(gy0), dy(gy1)
        along = (y1 - y0) if vertical else (x1 - x0)
        m = along // len(pattern)
        if m < 2:
            continue
        tl, tr = b.position.top_left, b.position.top_right
        if (tr.y < tl.y) if vertical else (tr.x < tl.x):
            pattern = pattern[::-1]  # keep the original reading direction
        # Wipe the bar band only, across the whole picture length (quiet zones included, so no
        # sliver of an old bar survives); lines, captions etc. outside the band are kept.
        if vertical:
            x0, x1 = x0 - 1, x1 + 1
            wipe = (max(0, x0), max(0, dy(ax0)), min(im.width, x1), min(im.height, dy(ax1)))
        else:
            y0, y1 = y0 - 1, y1 + 1
            wipe = (max(0, dx(ax0)), max(0, y0), min(im.width, dx(ax1)), min(im.height, y1))
        before = im.crop(wipe)
        draw.rectangle((wipe[0], wipe[1], wipe[2] - 1, wipe[3] - 1), fill=255)
        start = (y0 if vertical else x0) + (along - m * len(pattern)) // 2
        shave = 1 if vertical and m >= 3 else 0
        i = 0
        while i < len(pattern):
            j = i
            while j < len(pattern) and pattern[j] == pattern[i]:
                j += 1
            if pattern[i]:
                a, z = start + i * m, start + j * m - 1 - shave
                draw.rectangle((x0, a, x1 - 1, z) if vertical else (a, y0, z, y1 - 1), fill=0)
            i = j
        pad = 12
        check = im.crop((max(0, x0 - pad), max(0, y0 - pad), x1 + pad, y1 + pad))
        ident = lambda x: (x.text, x.bytes, x.symbology_identifier, x.content_type)
        if [ident(x) for x in zxingcpp.read_barcodes(check, formats=b.format)] != [ident(b)]:
            im.paste(before, wipe[:2])  # redraw didn't verify: keep the original


def _bar_band(rows):
    """rows: dark share (0-255) of each line across a barcode picture. Returns (start, end) of
    the bars: the longest run of non-blank lines, if every line in it has the same dark share
    (a bar pattern repeats on every line); None if anything else touches the bars."""
    runs, i = [], 0
    while i < len(rows):
        if rows[i] > 0:
            j = i
            while j < len(rows) and rows[j] > 0:
                j += 1
            runs.append((i, j))
            i = j
        else:
            i += 1
    if not runs:
        return None
    a, z = max(runs, key=lambda t: t[1] - t[0])
    while z - a > 4 and abs(rows[a] - rows[a + 1]) > 6:
        a += 1  # resampling can soften the first/last line
    while z - a > 4 and abs(rows[z - 1] - rows[z - 2]) > 6:
        z -= 1
    mid = sorted(rows[a:z])[(z - a) // 2]
    if z - a < 8 or not 20 < mid < 235 or any(abs(v - mid) > 6 for v in rows[a:z]):
        return None
    return a, z


def _page_bitmap(page, bold=0):
    """Page -> (width_bytes, height, bits) with 1 = no dot, 0 = black dot (TSPL BITMAP)."""
    from PIL import Image
    im = render(page, bold)
    wb = (im.width + 7) // 8
    canvas = Image.new('1', (wb * 8, im.height), 1)
    canvas.paste(im, (0, 0))
    return wb, im.height, canvas.tobytes()  # PIL '1': black = 0 bit, matches TSPL


def to_tspl(pdf_bytes, pages=None, bold_pages=()):
    """4x6 PDF -> TSPL job bytes, one label per page (only `pages`, 0-based, if given).
    Pages in bold_pages (the invoices) get INVOICE_BOLD text weight."""
    bold = int(os.environ.get('INVOICE_BOLD', '1'))
    doc = fitz.open(stream=pdf_bytes, filetype='pdf')
    w_mm = doc[0].rect.width / 72 * 25.4
    h_mm = doc[0].rect.height / 72 * 25.4
    head = (f'SIZE {w_mm:.1f} mm,{h_mm:.1f} mm\r\n'
            f'GAP {os.environ.get("TSPL_GAP", "3 mm,0 mm")}\r\n'
            f'DIRECTION {os.environ.get("TSPL_DIRECTION", "1")},0\r\n'
            f'REFERENCE 0,0\r\n'
            f'DENSITY {os.environ.get("TSPL_DENSITY", "12")}\r\n'
            f'SPEED {os.environ.get("TSPL_SPEED", "2")}\r\n').encode()
    out = [head]
    for i, page in enumerate(doc):
        if pages is not None and i not in pages:
            continue
        wb, h, bits = _page_bitmap(page, bold if i in bold_pages else 0)
        out += [b'CLS\r\n', f'BITMAP 0,0,{wb},{h},0,'.encode(), bits, b'\r\nPRINT 1,1\r\n']
    return b''.join(out), (len(doc) if pages is None else len(pages))


def _attr(tag, name, value):
    n, v = name.encode(), value.encode()
    return struct.pack('>BH', tag, len(n)) + n + struct.pack('>H', len(v)) + v


DEVICE_TIMEOUT = 30  # seconds; a printer out of labels or switched off stops accepting data


def _device_path(uri):
    """The device file for a file:// URI (file:///dev/usb/lp0 or file://localhost/...)
    or a bare /dev path; None for anything else (e.g. ipp://)."""
    if uri.startswith('/dev/'):
        return uri
    u = urllib.parse.urlparse(uri)
    if u.scheme != 'file' or u.netloc not in ('', 'localhost') or not u.path:
        return None
    return urllib.parse.unquote(u.path)


def _send_device(data, path, timeout=DEVICE_TIMEOUT):
    """Write raw TSPL to the printer's device file (e.g. /dev/usb/lp0).

    Non-blocking writes against one deadline: when it passes, the device is closed
    and nothing more is sent, so a printer that recovers later cannot print a job
    that was already reported as failed (which would duplicate labels on a retry)."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        raise RuntimeError(f'printer not connected ({path} does not exist)')
    except PermissionError:
        raise RuntimeError(f'no permission to write to the printer ({path})')
    except OSError as e:
        if e.errno in (errno.ENXIO, errno.ENODEV):
            raise RuntimeError(f'printer not connected ({path})')
        raise RuntimeError(f'printer error ({e.strerror or e})')
    deadline = time.monotonic() + timeout
    view, sent = memoryview(data), 0
    try:
        poller = select.poll()
        poller.register(fd, select.POLLOUT)
        while view:
            left = deadline - time.monotonic()
            if left <= 0:
                partly = (f' after {sent} of {len(data)} bytes: check for a partly printed label'
                          ' before printing again') if sent else ''
                raise RuntimeError(f'printer not responding (out of labels, lid open or switched off?){partly}')
            if not poller.poll(max(1, int(left * 1000))):
                continue
            try:
                n = os.write(fd, view)
            except BlockingIOError:
                continue
            except OSError as e:
                raise RuntimeError(f'printer error ({e.strerror or e})')
            view, sent = view[n:], sent + n
    finally:
        os.close(fd)
    return None  # a device has no job id


BRIDGE_TIMEOUT = 45  # seconds; above the bridge's own 30 s job deadline (+ status check and lock wait)


def _bridge_path(uri):
    """The socket path for a unix:// URI (unix:///run/awb-printer/print.sock), else None."""
    u = urllib.parse.urlparse(uri)
    if u.scheme != 'unix' or u.netloc not in ('', 'localhost') or not u.path:
        return None
    return urllib.parse.unquote(u.path)


def _bridge(path, request, data=b'', timeout=BRIDGE_TIMEOUT):
    """One request to the USB printer bridge (bridge/printer_bridge.py): a JSON header line,
    the payload, then one JSON reply line. Returns the reply; RuntimeError on any failure."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        try:
            s.connect(path)
        except (FileNotFoundError, ConnectionRefusedError):
            raise RuntimeError('printer bridge not running')
        except PermissionError:
            raise RuntimeError(f'no permission to use the printer bridge socket ({path})')
        except OSError as e:
            raise RuntimeError(f'printer bridge not reachable ({e.strerror or e})')
        try:
            s.sendall(json.dumps(request).encode() + b'\n' + data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the bridge refused early (e.g. job too large): its reply is still waiting
        except socket.timeout:
            raise RuntimeError('printer bridge did not take the job in time; nothing was printed')
        buf = b''
        try:
            while b'\n' not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        except socket.timeout:
            raise RuntimeError('printer bridge did not answer in time: check whether the labels'
                               ' printed before printing again')
        except OSError as e:
            raise RuntimeError(f'printer bridge connection failed ({e.strerror or e})')
    finally:
        s.close()
    try:
        reply = json.loads(buf.split(b'\n', 1)[0])
    except ValueError:
        raise RuntimeError('printer bridge gave no answer (crashed?): check whether the labels'
                           ' printed before printing again')
    if not reply.get('ok'):
        raise RuntimeError(reply.get('error') or 'printer bridge error')
    return reply


# The bridge reports a job done once its bytes are on USB, but the printer keeps printing for
# a while (6 in per label at SPEED in/s). While it does, it may not answer the bridge's status
# query in time, so the bridge says "did not answer the status check". awb remembers when the
# labels it sent should be out and, until then, reports that as printing and retries a new job
# (the bridge checks status *before* sending anything, so a refused job printed nothing).
STATUS_SILENT = 'printer did not answer the status check'
BUSY_MARGIN = 5      # seconds on top of the estimated print time
BUSY_RETRY_EVERY = 2  # seconds between retries of a job refused while the printer is busy
_busy_until = 0.0


def _print_seconds(data):
    """Rough time for the printer to physically print a TSPL job."""
    labels = len(re.findall(rb'\r\nPRINT \d+(?:,(\d+))?', data)) or 1
    m = re.search(rb'SPEED (\d+(?:\.\d+)?)', data)
    speed = float(m.group(1)) if m else 4.0
    return labels * 6.2 / max(speed, 1.0)


def _busy():
    return time.monotonic() < _busy_until


def status(uri=URI):
    """Printer status from the USB bridge: {'ready', 'printing', 'message'}. None when the
    printer is not behind the bridge (ipp://, file://): nothing to ask without printing.
    Raises RuntimeError with a readable message (bridge down, printer not connected, ...)."""
    path = _bridge_path(uri)
    if path is None:
        return None
    try:
        r = _bridge(path, {'op': 'status'}, timeout=10)
    except RuntimeError as e:
        if str(e).startswith(STATUS_SILENT) and _busy():
            return {'ready': True, 'printing': True, 'message': 'printing'}
        raise
    return {'ready': bool(r.get('ready')), 'printing': bool(r.get('printing')), 'message': r.get('message', '')}


def send(data, job_name='awb labels', uri=URI):
    """Send raw TSPL to the printer: through the USB bridge for unix:// URIs, straight to
    its USB device for file:// or /dev URIs, otherwise as an IPP Print-Job to a raw CUPS
    queue. Returns the IPP job id (None for the bridge or a device)."""
    global _busy_until
    bridge = _bridge_path(uri)
    if bridge is not None:
        while True:
            try:
                _bridge(bridge, {'op': 'print', 'bytes': len(data)}, data)
                break
            except RuntimeError as e:
                if not (str(e).startswith(STATUS_SILENT) and _busy()):
                    raise
                time.sleep(BUSY_RETRY_EVERY)  # still printing the previous labels; nothing was sent
        _busy_until = time.monotonic() + _print_seconds(data) + BUSY_MARGIN
        return None
    path = _device_path(uri)
    if path is not None:
        return _send_device(data, path)
    req = (struct.pack('>HHI', 0x0200, 0x0002, 1) + b'\x01'
           + _attr(0x47, 'attributes-charset', 'utf-8')
           + _attr(0x48, 'attributes-natural-language', 'en')
           + _attr(0x45, 'printer-uri', uri)
           + _attr(0x42, 'requesting-user-name', 'awb')
           + _attr(0x42, 'job-name', job_name)
           + _attr(0x49, 'document-format', 'application/vnd.cups-raw')
           + b'\x03' + data)
    http = uri.replace('ipp://', 'http://', 1).replace('ipps://', 'https://', 1)
    try:
        r = urllib.request.urlopen(urllib.request.Request(
            http, req, {'Content-Type': 'application/ipp'}), timeout=30).read()
    except OSError as e:
        raise RuntimeError(f'cannot reach the print server ({getattr(e, "reason", e)})')
    status = struct.unpack('>H', r[2:4])[0]
    if status >= 0x0100:
        msg = {0x0406: 'printer queue not found on the print server (not set up yet?)',
               0x0507: 'printer not accepting jobs'}.get(status, f'IPP status 0x{status:04x}')
        raise RuntimeError(msg)
    i = r.find(b'job-id')
    return struct.unpack('>i', r[i + 8:i + 12])[0] if i > 0 else None
