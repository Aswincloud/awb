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
* `app/printer.py`: 4×6 PDF → TSPL (1-bit, 203 dpi) → the USB printer bridge (or a raw CUPS queue over IPP). No printer driver.
* `bridge/printer_bridge.py`: the root USB printer bridge sidecar (see Printing).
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
awb renders each 4×6 page to 1-bit TSPL itself (no CUPS, no printer driver) and hands the bytes
to a small root **USB printer bridge** sidecar, which writes them to the Helett over USB:

    TrueNAS host USB ──passthrough──▶ ubuntu LXC: raw usbfs node /dev/bus/usb/<bus>/<addr>
        ──bind mount──▶ printer-bridge container (root, libusb, no network)
        ◀──Unix socket /run/awb-printer/print.sock (root:1002, 0660)── awb container (uid 1002)

* **TrueNAS → LXC**: the printer is passed through to the `ubuntu` container (TrueNAS: Containers →
  ubuntu → Devices → USB, matched by vendor `353d` / product `1232`). In the LXC it is only a raw
  usbfs node, root-only (0700), renumbered on every replug; there is no udev and no `usblp`
  driver, so no `/dev/usb/lp0`.
* **printer-bridge** (`bridge/`): bind-mounts the whole `/dev/bus/usb` tree (with a device cgroup
  rule for USB major 189) so replugs keep working, and finds the printer by vendor/product id on
  every job. Per job it claims interface 0, first asks the printer's status (`<ESC>!?`) and
  refuses with a readable reason (out of labels, head open, paper jam, paused, …) without sending
  anything, then writes the job against one 30 s deadline. At the deadline it stops at once, so a
  printer that recovers later never prints a job already reported as failed (a retry would
  duplicate labels); the error says how many bytes went out when a label may be partly printed.
  One job at a time; each one runs in a short-lived worker process so libusb rescans the bus.
* **awb** stays non-root (`user: "1002:1002"`) and uses `PRINTER_URI: unix:///run/awb-printer/print.sock`.
  `GET /api/printer` shows the bridge's status next to the Print button.

Why the split: least privilege. Opening the usbfs node needs root, but awb parses PDFs uploaded
from the web. So only the bridge, a few hundred lines that never parse a PDF and have no network,
runs as root and touches USB; everything that handles uploads stays unprivileged.

Bridge protocol (one job per connection): a JSON line `{"op":"print","bytes":N}` followed by N raw
bytes, or `{"op":"status"}`; the reply is one JSON line (`{"ok":true,...}` or
`{"ok":false,"error":"..."}`). Jobs are capped at 64 MB. Logs are one line per job (size, result,
duration), never label contents: `docker compose logs printer-bridge`.

Other targets still work: `PRINTER_URI: ipp://host:631/printers/<queue>` for a raw CUPS queue on
another machine, or `file:///dev/usb/lp0` for a printer that has a writable `usblp` device.
If the output is upside down, set `TSPL_DIRECTION: 0`; too light or dark, `TSPL_DENSITY` (0-15);
continuous (no-gap) roll, `TSPL_GAP: "0,0"`. Restart with `docker compose up -d`.

## Scan log
Every Pack Check scan is POSTed to `/api/scan` and appended to `data/scans.jsonl` (awb, order, code, channel, sku, status packed|dup|cancelled|notfound, ts ms). Read with `GET /api/scans?since=<ms>`. On first load the scanner uploads its old localStorage scans once (backfill).
