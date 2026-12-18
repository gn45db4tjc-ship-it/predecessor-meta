"""Temporary read-only probe of the official Faith hero page (removed after use)."""
import re, sys, hashlib
sys.path.insert(0, '.')
import predecessor_meta as pm
for url in ['https://www.predecessorgame.com/en-US/heroes/faith', 'https://www.predecessorgame.com/en-US/heroes/valmont']:
    try:
        body, status, secs = pm.http_get(url)
    except Exception as e:
        print('==', url, 'ERROR', e); continue
    print('==', url, status, len(body), hashlib.sha256(body.encode()).hexdigest())
    text = re.sub(r'<script[\s\S]*?</script>', ' ', body)
    text = re.sub(r'<[^>]+>', ' | ', text)
    text = re.sub(r'(\s*\|\s*)+', ' | ', re.sub(r'\s+', ' ', text))
    for k in ['Support', 'Midlane', 'Carry', 'Jungle', 'Offlane', 'Role', 'role', 'Faith', 'Enchanter', 'Mage', 'Class']:
        for m in list(re.finditer(k, text))[:3]:
            print('  ', k, '...', text[max(0, m.start()-150):m.start()+150])
    for m in re.finditer(r'(?:"role"|"roles"|"class")[^\]]{0,200}', body):
        print('   json', m.group(0)[:220])
