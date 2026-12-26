# awb.aswincloud.com

Two tools for packing Amazon / Flipkart / Meesho orders, LAN + Tailscale only.

* `/` (also `/convert`) **PDF → 4×6**: upload Amazon Easy Ship, Flipkart or Meesho label PDFs (A4) and get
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
The Helett H30C Lite is plugged into the **TrueNAS host's** USB. A small root-only bridge
(`bridge/printer_bridge.py`) runs **on the host** as the TrueNAS custom app
`awb-printer-bridge` (`bridge/truenas-app.yaml`):

- It mounts the host's `/dev/bus/usb` tree and finds the printer by vendor/product id
  (`353d:1232`) for every job, so switching the printer off and on just works. It used to run
  next to awb with the USB device passed through to the `ubuntu` container, but TrueNAS can't
  re-attach USB to a running container, so every printer power cycle lost the printer.
- It has no network. Its Unix socket is at `/mnt/DATA/data/awb-printer/print.sock`
  (`root:1002`, mode 0660). The host already shares that folder into the `ubuntu` container as
  `/mnt/DATA/awb-printer`, with the same uids, and awb mounts it at `/run/awb-printer`.
- Before printing it asks the printer for its status (TSPL `<ESC>!?`) and refuses with a clear
  message when it is out of labels, the head is open, the paper is jammed or the printer is
  paused. Writes have a 30 s deadline: on timeout it stops, so a printer that recovers later
  can't print a job that was already reported as failed.
- awb stays non-root (uid 1002) and only renders TSPL; `GET /api/printer` shows the status.

**Updating the bridge**: build `bridge/`, load the image on the host, then bump the tag in
`bridge/truenas-app.yaml` and the app (see the comments in that file).

Print settings are defaults in `app/printer.py` (darkness 12, speed 2, direction 1, gap 3 mm);
override them with `TSPL_DENSITY`, `TSPL_SPEED`, `TSPL_DIRECTION` or `TSPL_GAP` under `awb` in
`docker-compose.yml`, then `docker compose up -d`.

## Order status (23 Dec 2026)
* `/scan` shows the dispatch date (label pickup date for Amazon, else the marketplace dispatch-by) as TODAY / Tomorrow / date.
* `/` has an order search (`GET /api/status?q=`): 3D print plates from the print plan, label uploaded / printed (`data/prints.jsonl`, written by `/api/print`), packed (scan log), dispatch date, picked up / delivered, marketplace status. The marketplace + plan data comes from `data/enrich.json`, rebuilt every 30 min by the agent (`scripts/awb_enrich.py`).
* `/` lists the open orders whose label is not printed yet (`GET /api/unprinted`), earliest dispatch first, with a Copy ID button, the 3D print state, and a Print button when the label's PDF is still here (7 days). A Flipkart order is listed only from its `label_from` time (Flipkart's `dispatchAfterDate`, 8 AM the day before dispatch-by), because its label cannot be made earlier. An order leaves the list when its label is sent to the printer, it is scanned in Pack Check, or it is picked up or cancelled. Labels uploaded before `prints.jsonl` starts are left out.

## Scan log
Every Pack Check scan is POSTed to `/api/scan` and appended to `data/scans.jsonl` (awb, order, code, channel, sku, status packed|dup|cancelled|notfound, ts ms). Read with `GET /api/scans?since=<ms>`. On first load the scanner uploads its old localStorage scans once (backfill).
