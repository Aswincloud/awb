"""Print a 4x6 PDF on the thermal label printer (Helett H30C Lite, 203 dpi, TSPL).

The printer hangs off the Raspberry Pi's USB; CUPS there has a *raw* queue for it,
so this module renders each page to 1-bit at 203 dpi itself, wraps it in TSPL
and hands the bytes to CUPS over IPP (no printer driver anywhere).

Env (all optional):
  PRINTER_URI    ipp://192.168.0.44:631/printers/helett
  TSPL_GAP       "3 mm,0 mm"   gap between die-cut labels ("0,0" for continuous)
  TSPL_DENSITY   8             darkness 0-15
  TSPL_SPEED     4             inches/s
  TSPL_DIRECTION 1             1 or 0: flips the print 180° if labels come out upside down
  INVOICE_BOLD   1             invoice text weight: 0 = plain, 1 = slightly bolder (picked on paper), 2 = bold.
                 A4 invoices are shrunk ~50% onto 4x6, so their small text ends up 1 dot thick,
                 which thermal heads print faint/broken. Labels are always plain (barcode bar
                 widths must not change).
"""
import os, struct, urllib.request
import fitz

DPI = 203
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
            f'DENSITY {os.environ.get("TSPL_DENSITY", "8")}\r\n'
            f'SPEED {os.environ.get("TSPL_SPEED", "4")}\r\n').encode()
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


def send(data, job_name='awb labels', uri=URI):
    """IPP Print-Job of raw bytes to CUPS. Returns the job id."""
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
        raise RuntimeError(f'cannot reach the print server on the Pi ({getattr(e, "reason", e)})')
    status = struct.unpack('>H', r[2:4])[0]
    if status >= 0x0100:
        msg = {0x0406: 'printer queue not found on the Pi (not set up yet?)',
               0x0507: 'printer not accepting jobs'}.get(status, f'IPP status 0x{status:04x}')
        raise RuntimeError(msg)
    i = r.find(b'job-id')
    return struct.unpack('>i', r[i + 8:i + 12])[0] if i > 0 else None
