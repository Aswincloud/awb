# awb.aswincloud.com

Two tools for packing Amazon / Flipkart orders, LAN + Tailscale only.

* `/` (also `/convert`) **PDF → 4×6**: upload Amazon Easy Ship or Flipkart label PDFs (A4) and get
  one 4×6 PDF for the Helett H30C Lite thermal printer: each label followed by its invoice
  (cropped; wide invoices rotated sideways). **Print** sends it straight to the printer;
  untick "Print invoices too" to print only the labels.
  Every label converted is also added to Pack Check (AWB → order + items, read from the PDF itself).
* `/scan` **Pack Check**: live camera scanner. Point at the AWB barcode and it shows the
  product photo, qty and variant. It warns on a repeat scan or a cancelled order.

## Layout
* `app/labels.py`: PDF detection, cropping and parsing (PyMuPDF + zxing-cpp).
* `app/main.py`: FastAPI app.
* `app/printer.py`: 4×6 PDF → TSPL (1-bit, 203 dpi) → raw CUPS queue over IPP. No printer driver.
* `app/static/`: `convert.html` (converter), `index.html` (scanner).
* `tools/pi-add-printer.sh`: run on the Pi once the printer is plugged in; adds the `helett` queue.
* `tools/amz_images.py <img dir>`: download the Amazon main image for every seller SKU (SP-API).
* `data/` (not in git): `awb.json` store, `enrich.json` (optional extra fields per AWB or
  order id, e.g. `{"<order>": {"cancelled": true, "shipby": "2026-12-16", "cod": true}}`,
  can be filled from SP-API), `img/<SKU>.jpg` product photos, `out/` generated PDFs (kept 7 days).
* `nginx/awb.conf`: copy to `/etc/nginx/sites-available/awb`.

## Run
    docker compose up -d --build

## Printing
The Helett printer is plugged into the TrueNAS host's USB. It is passed through to the
`ubuntu` container (TrueNAS: Containers → ubuntu → Devices → USB, matched by vendor
`353d` / product `1232`), shows up as `/dev/usb/lp0`, and is mapped into the `awb`
container. awb renders each 4×6 page to 1-bit TSPL itself and writes the bytes straight
to the device (`PRINTER_URI: file:///dev/usb/lp0`): no CUPS and no printer driver.
A raw CUPS queue on another machine still works: set `PRINTER_URI` to `ipp://host:631/printers/<queue>`.
If the output is upside down, set `TSPL_DIRECTION: 0`; too light or dark, `TSPL_DENSITY` (0-15);
continuous (no-gap) roll, `TSPL_GAP: "0,0"`. Restart with `docker compose up -d`.

## Scan log
Every Pack Check scan is POSTed to `/api/scan` and appended to `data/scans.jsonl` (awb, order, code, channel, sku, status packed|dup|cancelled|notfound, ts ms). Read with `GET /api/scans?since=<ms>`. On first load the scanner uploads its old localStorage scans once (backfill).
