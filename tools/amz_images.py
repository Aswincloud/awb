"""Download the Amazon main image of every seller SKU into an img dir (img/<SKU>.jpg, 800px)."""
import json, os, re, sys, time, urllib.request, urllib.parse
out = sys.argv[1]; os.makedirs(out, exist_ok=True)
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
env = {k: v.strip().strip('"').strip("'") for k, v in (l.strip().split('=', 1) for l in open('/workspace/agent/.amz/creds.env') if '=' in l)}
tok = json.load(op.open(urllib.request.Request('https://api.amazon.com/auth/o2/token', urllib.parse.urlencode({'grant_type': 'refresh_token', 'refresh_token': env['REFRESH_TOKEN'], 'client_id': env['CLIENT_ID'], 'client_secret': env['CLIENT_SECRET']}).encode())))['access_token']
def call(path):
    for a in range(6):
        try: return json.load(op.open(urllib.request.Request('https://sellingpartnerapi-eu.amazon.com' + path, headers={'x-amz-access-token': tok})))
        except urllib.error.HTTPError as e:
            if e.code == 429: time.sleep(2 + a * 2); continue
            raise
skus, page = {}, None
while True:
    q = {'marketplaceIds': 'A21TJRUUN4KGV', 'includedData': 'summaries', 'pageSize': 20}
    if page: q['pageToken'] = page
    j = call(f"/listings/2021-08-01/items/{env['SELLER_ID']}?" + urllib.parse.urlencode(q))
    for it in j.get('items', []):
        s = it['sku']; sm = (it.get('summaries') or [{}])[0]
        skus[s] = ((sm.get('mainImage') or {}).get('link'), sm.get('itemName', ''), sm.get('status'))
    page = (j.get('pagination') or {}).get('nextToken')
    if not page: break
    time.sleep(0.6)
got = noimg = 0
for s, (link, name, st) in sorted(skus.items()):
    fn = os.path.join(out, re.sub(r'[^A-Za-z0-9_-]', '_', s) + '.jpg')
    if not link: noimg += 1; print('NO IMAGE', s); continue
    if os.path.exists(fn): continue
    try:
        open(fn, 'wb').write(op.open(urllib.request.Request(link.replace('.jpg', '._SL800_.jpg'), headers={'User-Agent': 'Mozilla/5.0'})).read()); got += 1
    except Exception as e: print('FAIL', s, e)
print(len(skus), 'skus;', got, 'downloaded;', noimg, 'without image')
json.dump({s: v[1] for s, v in skus.items()}, open(os.path.join(out, '..', 'amz_skus.json'), 'w'), indent=1)
