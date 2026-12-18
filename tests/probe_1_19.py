"""Temporary read-only probe of the Statz items page (removed after use)."""
import re, sys
sys.path.insert(0, '.')
import predecessor_meta as pm
body, status, secs = pm.http_get('https://statz.gg/predecessor/items')
print('status', status, len(body))
cards = [m.start() for m in re.finditer(r'<div class="item-collection-card"', body)]
print('cards', len(cards))
want = ['Kingsbane', 'Stigmata', 'Infused Bracers', 'Tempest', 'Pendant', 'Elafrost', 'Sentry']
for i, s in enumerate(cards):
    e = cards[i+1] if i+1 < len(cards) else s+6000
    chunk = body[s:e]
    name = re.search(r'item-collection-card--name">([^<]+)<', chunk)
    nm = name.group(1) if name else '?'
    if any(w in nm for w in want) or i < 1:
        print('=== CARD', i, nm)
        print(re.sub(r'\s+', ' ', chunk)[:5000])
print('=== HEAD of list context')
print(re.sub(r'\s+', ' ', body[cards[0]-3000:cards[0]])[:3000])
print('=== TAIL after last card')
print(re.sub(r'\s+', ' ', body[cards[-1]:cards[-1]+8000])[-3000:])
names = re.findall(r'item-collection-card--name">([^<]+)<', body)
print('ALLNAMES', len(names), names)
