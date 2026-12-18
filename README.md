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
The printer is on the Raspberry Pi's USB. CUPS there shares a raw queue `helett` with the LAN
(`cupsctl --share-printers`, remote admin stays off; `IdleExitTimeout=0` so cupsd stays up
and listening on :631 instead of exiting when idle). `PRINTER_URI` in `docker-compose.yml` points at it.
`cupsd.conf` `<Location />` also has `Allow 100.64.0.0/10` so the tailnet can print (`@LOCAL` alone
doesn't cover Tailscale); re-check it after any `cupsctl --share-printers` run, which rewrites that block.

**⌘P from a Mac:** Printers & Scanners → Add → IP: `192.168.0.44` (or the Pi's tailnet IP),
protocol IPP, queue `printers/helett`, driver: the Helett one installed on the Mac (not AirPrint/Generic,
since the queue is raw and passes the Mac driver's TSPL straight through).

First time the printer is connected: plug it in, load the labels, then on the Pi run
`./pi-add-printer.sh`. Then hit Print on a small batch.
Defaults are darkness 12, speed 2 (chosen on paper; speed 2 takes about twice as long per label as 4).
If the output is upside down, set `TSPL_DIRECTION: 0`; too light or dark, `TSPL_DENSITY` (0-15);
continuous (no-gap) roll, `TSPL_GAP: "0,0"`. Restart with `docker compose up -d`.

Barcodes that arrive as small pictures (Flipkart's AWB barcodes) are decoded and redrawn with
whole-dot modules before printing; the vertical one also gets bars 1 dot thinner to offset thermal
heat bleed. Anything that doesn't decode and re-verify is printed as-is.

The printer speaks TSPL (confirmed from Helett's own Linux driver, `aiyinex-printer-driver` 3.0.2,
whose CUPS filter emits the same SIZE/GAP/DENSITY/BITMAP/PRINT commands; its defaults are also gap
labels, density 8). That driver has an arm64 .deb and is a fallback only if raw TSPL ever misbehaves.

## Scan log
Every Pack Check scan is POSTed to `/api/scan` and appended to `data/scans.jsonl` (awb, order, code, channel, sku, status packed|dup|cancelled|notfound, ts ms). Read with `GET /api/scans?since=<ms>`. On first load the scanner uploads its old localStorage scans once (backfill).
