# awb.aswincloud.com

Two tools for packing Amazon / Flipkart orders, LAN + Tailscale only.

* `/` (also `/convert`) **PDF → 4×6**: upload Amazon Easy Ship or Flipkart label PDFs (A4) and get
  one 4×6 PDF for the Helett H30C Lite thermal printer: each label followed by its invoice
  (cropped; wide invoices rotated sideways). Every label converted is also added to
  Pack Check (AWB → order + items, read from the PDF itself).
* `/scan` **Pack Check**: live camera scanner. Point at the AWB barcode and it shows the
  product photo, qty and variant. It warns on a repeat scan or a cancelled order.

## Layout
* `app/labels.py`: PDF detection, cropping and parsing (PyMuPDF + zxing-cpp).
* `app/main.py`: FastAPI app.
* `app/static/`: `convert.html` (converter), `index.html` (scanner).
* `tools/amz_images.py <img dir>`: download the Amazon main image for every seller SKU (SP-API).
* `data/` (not in git): `awb.json` store, `enrich.json` (optional extra fields per AWB or
  order id, e.g. `{"<order>": {"cancelled": true, "shipby": "2026-12-16", "cod": true}}`,
  can be filled from SP-API), `img/<SKU>.jpg` product photos, `out/` generated PDFs (kept 7 days).
* `nginx/awb.conf`: copy to `/etc/nginx/sites-available/awb`.

## Run
    docker compose up -d --build

## TODO: print straight from the site
A Print button that sends the 4×6 PDF to the thermal printer via a CUPS queue
(`/api/print` running `lp` on the generated labels PDF).
