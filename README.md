# awb.aswincloud.com

Two tools for packing Amazon / Flipkart orders, LAN + Tailscale only.

* `/` **Pack Check**: live camera scanner. Point at the AWB barcode and it shows the
  product photo, qty and variant. It warns on a repeat scan or a cancelled order.
* `/convert` **PDF → 4×6**: upload Amazon Easy Ship or Flipkart label PDFs (A4) and get
  one 4×6 PDF for the Helett H30C Lite thermal printer. Every label converted is
  also added to Pack Check (AWB → order + items, read from the PDF itself).

## Layout
* `app/labels.py`: PDF detection, cropping and parsing (PyMuPDF + zxing-cpp).
* `app/main.py`: FastAPI app.
* `app/static/`: scanner + converter pages.
* `data/` (not in git): `awb.json` store, `enrich.json` (optional extra fields per AWB or
  order id, e.g. `{"<order>": {"cancelled": true, "shipby": "2026-12-16", "cod": true}}`,
  written by Andy from SP-API), `img/<SKU>.jpg` product photos, `out/` generated PDFs (kept 7 days).
* `nginx/awb.conf`: copy to `/etc/nginx/sites-available/awb`.

## Run
    docker compose up -d --build
