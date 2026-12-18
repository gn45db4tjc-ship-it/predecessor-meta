"""Temporary read-only probe of 1.19 source coverage (removed after use)."""
import re, sys, time, json
sys.path.insert(0, '.')
import predecessor_meta as pm

URLS = [
    'https://pred.gg/heroes',
    'https://pred.gg/heroes/faith',
    'https://pred.gg/items',
    'https://pred.gg/items/kingsbane',
    'https://statz.gg/predecessor/hero-tier-list',
    'https://statz.gg/predecessor/heroes/faith/build/support/gold',
    'https://statz.gg/predecessor/items',
    'https://statz.gg/predecessor/heroes/narbash/build/support/gold',
]
KEYS = ['Faith', 'Kingsbane', 'Voidbinder', 'Helix', '1.19', '1.18.2', 'Patch', 'patch', 'version', 'Version']
for url in URLS:
    time.sleep(2)
    try:
        body, status, secs = pm.http_get(url)
    except Exception as e:
        print('==', url, 'ERROR', type(e).__name__, str(e)[:300]); continue
    print('==', url, 'status', status, 'bytes', len(body))
    text = re.sub(r'\s+', ' ', body)
    for k in KEYS:
        hits = [m.start() for m in re.finditer(re.escape(k), text)]
        print('  ', k, len(hits))
        for h in hits[:3]:
            print('     ...', text[max(0, h-160):h+200].replace('\n', ' '))
    for m in re.finditer(r'<input[^>]*type="hidden"[^>]*>', body):
        print('   hidden', m.group(0)[:200])
try:
    items = json.loads(pm.http_get('https://omeda.city/items.json')[0])
    print('== omeda items', len(items), [i.get('display_name') for i in items if any(k in (i.get('display_name') or '') for k in ['Kingsbane','Voidbinder','Helix'])])
except Exception as e:
    print('omeda error', e)
