import json
d = json.load(open('items_full.json'))
lists = {'c': [], 't': [], 'm': []}
for o in d:
    for k, L in lists.items():
        if k in o:
            if o[k] not in L: L.append(o[k])
            o[k] = L.index(o[k])
s = json.dumps({'C': lists['c'], 'T': lists['t'], 'M': lists['m'], 'I': d}, separators=(',', ':'))
open('items_packed.json', 'w').write(s); print(len(s))
