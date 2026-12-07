"""Effective weather, group limits, and cross-ledger suspension."""
from .store import Reject, instant


def covers(record, at):
    return instant(record['from']) <= at < instant(record['until'])


def weather(store, at):
    records = store.all('weather')
    superseded = {r['replaces'] for r in records if r.get('replaces')}
    active = [r for r in records if r['id'] not in superseded and covers(r, at)]
    if not active:
        raise Reject('WEATHER_MISSING', [r['id'] for r in records])
    priority = max(r.get('priority', 0) for r in active)
    top = [r for r in active if r.get('priority', 0) == priority]
    if len({r['band'] for r in top}) != 1:
        raise Reject('WEATHER_CONFLICT', [r['id'] for r in top])
    return store.get('band', top[0]['band']), [r['id'] for r in top]


def groups(item):
    return set(item['shares']) | {item['group']}


def contribution(item, band, evidence):
    """One ledger item's per-group [weight, wind] load, the same accounting load() totals."""
    share = {group: [item['shares'].get(group, 0), 0] for group in groups(item)}
    try:
        share[item['group']][1] = item['area'] * band['coefficients'][item['aspect']]
    except KeyError:
        raise Reject('WIND_COEFFICIENT_MISSING', evidence, aspect=item['aspect']) from None
    return share


def load(store, at, extra=None, *, unknown_wind=False):
    band, evidence = (None, []) if unknown_wind else weather(store, at)
    initial_wind = None if unknown_wind else 0
    limits = {g['id']: dict(base=g.get('limit'), limit=g.get('limit'), evidence=[g['id']],
                            actual=[0, initial_wind], reserved=[0, initial_wind])
              for g in store.all('group')}
    for defect in store.all('defect'):
        if defect['at'] > at:
            continue
        for group, limit in defect['limits'].items():
            row = limits[group]
            if defect['state'] == 'released':
                row['evidence'].extend(p['id'] for p in store.all('proof')
                                       if p['id'] in defect['proofs'] and p['state'] == 'valid')
            elif row['limit'] is not None:
                row['limit'] = list(map(min, zip(row['limit'], limit)))
            row['evidence'].append(defect['id'])
            if defect['state'] != 'released' and defect.get('restriction_evidence'):
                row['evidence'].append(defect['restriction_evidence'])
    actual = [d for d in store.all('device') if d['state'] != 'removed']
    reserved = [r for r in store.all('request') if r['reserved'] and (extra is None or r['id'] != extra['id'])]
    for kind, items in [('actual', actual), ('reserved', reserved + ([extra] if extra else []))]:
        for item in items:
            if unknown_wind:
                for group in groups(item):
                    limits[group][kind][0] += item['shares'].get(group, 0)
                continue
            for group, (weight, wind) in contribution(item, band, evidence).items():
                limits[group][kind][0] += weight
                limits[group][kind][1] += wind
    return limits, evidence


def exceed(row, include_reserve=True):
    if row['limit'] is None:
        return True
    reserve = row['reserved'] if include_reserve else [0, 0]
    return any(a + b > limit for a, b, limit in zip(row['actual'], reserve, row['limit']))


def reconcile(store, cause, changed_groups=(), weather_changed=False):
    try:
        capacity, weather_ids = load(store, store.now)
        bad = {key for key, row in capacity.items() if exceed(row)}
        evidence = sorted({cause, *weather_ids})
    except Reject as exc:
        capacity = {}
        bad = {g['id'] for g in store.all('group')}
        evidence = sorted({cause, *exc.result['evidence']})
    affected = set(changed_groups)
    if capacity:
        evidence = sorted({*evidence, *(ref for key in bad | affected for ref in capacity[key]['evidence'])})
    for request in store.all('request'):
        relevant = affected | (bad if request['reserved'] else set())
        if request['state'] in ('reserved','held') and groups(request) & relevant:
            store.put('request', request['id'], dict(request, state='held', evidence=evidence))
            if request.get('permit'):
                permit = store.get('mount_permit', request['permit'])
                store.put('mount_permit', permit['id'], dict(permit, state='paused', evidence=evidence))
    from .crew import reconsider
    reconsider(store, evidence, affected, weather_changed)
    from .mount import sync_batches
    sync_batches(store)
    return {key: dict(row, unload_required=exceed(row, False),
                      operators=sorted({d['operator'] for d in store.all('device')
                                        if d['state'] != 'removed' and key in groups(d)}))
            for key, row in capacity.items()}


def weather_signature(store, at):
    try:
        band, evidence = weather(store, at)
        return band['id'], tuple(evidence)
    except Reject as exc:
        return exc.result['reason'], tuple(exc.result['evidence'])
