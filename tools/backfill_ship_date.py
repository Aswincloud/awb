"""Add ship_date (OCR of the Amazon label's 'Ship Date:') to stored AWBs that lack it,
from the 4x6 PDFs in data/out. Run inside the container:
  docker exec awb python3 /app/../tools/backfill_ship_date.py   (or copy in)"""
import json, glob, sys
sys.path.insert(0, '/app')
import fitz
from labels import amz_ship_date, _decode
STORE = '/data/awb.json'
store = json.load(open(STORE))
need = {k for k, v in store.items() if v.get('channel') == 'Amazon' and not v.get('ship_date')}
found = {}
for f in sorted(glob.glob('/data/out/labels-4x6-*.pdf'), reverse=True):
    for p in fitz.open(f):
        if len(p.get_text().strip()) < 5 and p.get_images():
            awb = _decode(p, p.rect)
            if awb in need and awb not in found:
                sd = amz_ship_date(p)
                if sd:
                    found[awb] = sd
store = json.load(open(STORE))
for k, v in found.items():
    if k in store:
        store[k]['ship_date'] = v
json.dump(store, open(STORE, 'w'), ensure_ascii=False)
print(f'ship_date added to {len(found)} of {len(need)}')
