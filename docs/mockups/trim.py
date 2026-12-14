import json
d = json.load(open('items_full.json'))
tot = {}
for o in d:
    for k, v in o.items():
        tot[k] = tot.get(k, 0) + len(json.dumps(v, separators=(',', ':'))) + len(k) + 4
print(sorted(tot.items(), key=lambda kv: -kv[1])[:8])
for o in d:
    if 'ui' in o and len(o['ui']) > 10: o['uin'] = len(o['ui']); o['ui'] = o['ui'][:10]
    if 'd' in o and len(o['d']) > 170: o['d'] = o['d'][:167].rstrip() + '…'
    if not o.get('sp'): o.pop('sp', None)
    if not o['sb']: o.pop('sb')
    if not o['mv']: o.pop('mv'); o.pop('m')
    if not o['t']: o.pop('t')
s = json.dumps(d, separators=(',', ':'))
open('items_full.json', 'w').write(s); print(len(s))
