"""Reservations and physical attachment generations."""
from itertools import permutations

from .capacity import contribution, exceed, groups, load, reconcile, weather, covers
from .store import Reject, decision, instant, integer


def request(s, c):
    bracket = s.get('bracket', c['bracket'])
    segment = s.get('segment', bracket['segment'])
    action = c['action']
    if action not in ('install', 'replace', 'remove'):
        raise ValueError('invalid attachment action')
    if action != 'install':
        target = s.expect('device', c['target'], c['target_revision'])
        if target['state'] == 'removed' or target['bracket'] != bracket['id'] or target['operator'] != c['operator']:
            raise Reject('TARGET_MISMATCH', [target['id'], bracket['id']])
    weight = integer(c.get('weight', 0))
    area = integer(c.get('area', 0))
    shares = {group: weight * percentage // 100 for group, percentage in bracket['cable_percent'].items()}
    if sum(shares.values()) != weight:
        raise Reject('CABLE_SHARE_MISMATCH', [bracket['id']], shares=shares, weight=weight)
    if c.get('segment', segment['id']) != segment['id'] or c.get('aspect', bracket['aspect']) != bracket['aspect']:
        raise Reject('BRACKET_LOCATION_MISMATCH', [bracket['id']])
    item = s.new('request', c['id'], dict(action=action, target=c.get('target'), bracket=bracket['id'],
                 segment=segment['id'], group=segment['group'], aspect=bracket['aspect'],
                 area=area, weight=weight, shares=shares, work_order=c['work_order'], device=c['device'],
                 operator=c['operator'], applicant=c['actor'], state='requested', reserved=False))
    return decision(evidence=[bracket['id'], segment['id']], object=item)


# Replacement batches. Each pair replaces one in-service generation; the old device
# stays on the books until a valid detach receipt lands. STEPS lists the remaining
# construction steps of a pair by how far it has progressed.
STEPS = {'requested': ('reserve', 'fix', 'accept', 'detach'),
         'reserved': ('fix', 'accept', 'detach'),
         'fixed': ('accept', 'detach'),
         'accepted': ('detach',),
         'done': ()}


def approved_batches(s):
    return [b for b in s.all('replacement') if b['state'] == 'approved']


def pair_generation(s, pair):
    for o in s.all('start'):
        if o['request'] == pair['request']:
            return o['generation']
    return None


def device_state(s, key):
    try:
        return s.get('device', key)['state']
    except Reject:
        return None


def pair_stage(s, pair):
    if device_state(s, pair['target']) == 'removed':
        return 'done'
    state = device_state(s, pair_generation(s, pair) or '')
    if state in ('fixed', 'accepted'):
        return state
    r = s.get('request', pair['request'])
    return 'reserved' if r['reserved'] or r['state'] in ('reserved', 'held') else 'requested'


def batch_paths(s, batch):
    return [dict(key=pair['request'], pair=pair, request=s.get('request', pair['request']),
                 target=s.get('device', pair['target']), stage=pair_stage(s, pair))
            for pair in batch['pairs']]


def simulate(s, at, paths, order, extra=None):
    """Replay every remaining step of the given paths in order against the ledger.

    Actual devices and effective reservations always count; a hypothetical detach
    only makes room for the steps sequenced after it. Neither the final net
    increment nor the first step alone can prove a whole sequence.
    """
    capacity, evidence = load(s, at, extra)
    band, _ = weather(s, at)
    state = {group: [list(row['actual']), list(row['reserved'])] for group, row in capacity.items()}
    limit = {group: row['limit'] for group, row in capacity.items()}
    loads = {p['key']: (contribution(p['request'], band, evidence),
                        contribution(p['target'], band, evidence)) for p in paths}
    stages = {p['key']: p['stage'] for p in paths}

    def fits():
        return all(limit[group] is not None and
                   all(a + r <= bound for a, r, bound in zip(actual, reserved, limit[group]))
                   for group, (actual, reserved) in state.items())

    def shift(vector, actual, reserved):
        for group, (weight, wind) in vector.items():
            state[group][0][0] += actual * weight
            state[group][0][1] += actual * wind
            state[group][1][0] += reserved * weight
            state[group][1][1] += reserved * wind

    feasible = fits()
    for path in order:
        if not feasible:
            break
        new, old = loads[path['key']]
        for step in STEPS[stages[path['key']]]:
            if step == 'reserve':
                shift(new, 0, 1)
            elif step == 'fix':
                shift(new, 1, -1)
            elif step == 'detach':
                shift(old, -1, 0)
            if not fits():
                feasible = False
                break
    return feasible, sorted(set(evidence))


def select_sequence(s, at, paths, extra=None):
    """The dispatch principle applied to the current ledger: deliver the heaviest
    replacement first, trying other completion orders only when the preferred one
    no longer fits. Returns (order, evidence); order is None when nothing completes."""
    remaining = [p for p in paths if p['stage'] != 'done']
    if not remaining:
        return (), []
    band, _ = weather(s, at)

    def rank(path):
        footprint = sum(sum(vector) for vector in contribution(path['request'], band, []).values())
        return -footprint, path['key']

    ordered = sorted(remaining, key=rank)
    feasible, evidence = [], []
    for order in permutations(ordered):
        ok, found = simulate(s, at, remaining, order, extra)
        evidence += found
        if ok:
            feasible.append(order)
    if not feasible:
        return None, sorted(set(evidence))
    rank_of = {p['key']: i for i, p in enumerate(ordered)}
    feasible.sort(key=lambda order: tuple(rank_of[p['key']] for p in order))
    return feasible[0], sorted(set(evidence))


def batch(s, c):
    pairs = c.get('pairs')
    if not isinstance(pairs, list) or not 1 <= len(pairs) <= 8:
        raise ValueError('one to eight replacement pairs required')
    seen_targets, seen_requests, resolved = set(), set(), []
    for pair in pairs:
        target = s.expect('device', pair['target'], pair['target_revision'])
        r = s.expect('request', pair['request'], pair['revision'])
        if target['id'] in seen_targets or r['id'] in seen_requests:
            raise ValueError('duplicate batch member')
        seen_targets.add(target['id'])
        seen_requests.add(r['id'])
        if (r['action'] != 'replace' or r.get('target') != target['id'] or
                r['operator'] != target['operator'] or r['bracket'] != target['bracket'] or
                target['state'] == 'removed'):
            raise Reject('BATCH_PAIR_MISMATCH', [target['id'], r['id']])
        if r['state'] != 'requested' or any(o['request'] == r['id'] for o in s.all('start')):
            raise Reject('BATCH_PAIR_STARTED', [r['id'], target['id']])
        resolved.append(dict(target=target['id'], request=r['id']))
    for old in approved_batches(s):
        clash = (seen_targets & set(old['targets'])) | (seen_requests & set(old['requests']))
        if clash:
            raise Reject('BATCH_MEMBER_COMMITTED', [old['id'], *sorted(clash)])
    selected, evidence = select_sequence(s, c['at'], batch_paths(s, dict(pairs=resolved)))
    if not selected:
        raise Reject('BATCH_SEQUENCE_INFEASIBLE', [p['request'] for p in resolved] + evidence)
    sequence = [p['key'] for p in selected]
    obj = s.new('replacement', c['id'], dict(actor=c['actor'], at=c['at'], state='approved',
                pairs=resolved, targets=sorted(seen_targets), requests=sorted(seen_requests),
                sequence=sequence,
                progress=[dict(target=p['target'], request=p['request'], generation=None,
                               stage='requested') for p in resolved]))
    return decision(evidence=[c['id'], *sequence, *evidence], object=obj, sequence=sequence)


def guard_detach(s, r):
    """A batched old generation keeps counting until its replacement is accepted."""
    for b in approved_batches(s):
        for pair in b['pairs']:
            if pair['target'] == r['target'] and device_state(s, pair_generation(s, pair) or '') != 'accepted':
                raise Reject('REPLACEMENT_NOT_ACCEPTED', [b['id'], pair['target'], pair['request']])


def check_batch_dispatch(s, r, at):
    """Keep a reservation consistent with every approved batch it touches.

    A batch member may only reserve when its path leads the current dispatch
    order; an outside request is refused only when it would crowd out every
    remaining completion sequence of an approved batch sharing its groups.
    Existing reservations and starts are inputs to the recheck, never replanned away.
    """
    batches = approved_batches(s)
    if not batches:
        return
    for b in batches:
        if r['id'] not in b['requests']:
            continue
        selected, evidence = select_sequence(s, at, batch_paths(s, b))
        if not selected:
            raise Reject('BATCH_SEQUENCE_INFEASIBLE', [b['id'], r['id'], *evidence])
        if selected[0]['key'] != r['id']:
            raise Reject('BATCH_OUT_OF_TURN', [b['id'], selected[0]['key'], r['id']])
    for b in batches:
        if r['id'] in b['requests']:
            continue
        paths = [p for p in batch_paths(s, b) if p['stage'] != 'done']
        if not paths or not groups(r) & {g for p in paths for g in groups(p['request'])}:
            continue
        selected, evidence = select_sequence(s, at, paths, extra=r)
        if not selected:
            raise Reject('BATCH_SEQUENCE_BLOCKED', [b['id'], r['id'], *evidence])


def sync_batches(s):
    for b in s.all('replacement'):
        if b['state'] != 'approved':
            continue
        paths = batch_paths(s, b)
        progress = [dict(target=p['pair']['target'], request=p['pair']['request'],
                         generation=pair_generation(s, p['pair']), stage=p['stage']) for p in paths]
        state = 'completed' if all(p['stage'] == 'done' for p in paths) else 'approved'
        sequence = b['sequence']
        if state == 'approved':
            try:
                selected, _ = select_sequence(s, s.now, paths)
                sequence = [p['key'] for p in selected] if selected else []
            except Reject:
                pass
        if state != b['state'] or progress != b['progress'] or sequence != b['sequence']:
            s.put('replacement', b['id'], dict(b, state=state, progress=progress, sequence=sequence))


def reserve(s, c):
    r = s.expect('request', c['request'], c['revision'])
    if r['state'] not in ('requested', 'held') or any(o['request'] == r['id'] and o['state'] == 'open' for o in s.all('start')):
        raise Reject('REQUEST_NOT_RESERVABLE', [r['id']])
    until = instant(c['until'])
    if not s.now < until or c['at'] < s.now:
        raise Reject('AUTHORIZATION_WINDOW', [r['id']])
    if r['action'] != 'install':
        target = s.get('device', r['target'])
        if target['state'] == 'removed':
            raise Reject('TARGET_REMOVED', [target['id']])
    capacity, evidence = load(s, c['at'], r if r['action'] != 'remove' else None)
    failures = {}
    for group in sorted(groups(r)):
        row = capacity[group]
        evidence += row['evidence']
        if row['limit'] is None:
            failures[group] = 'BASELINE_MISSING'
        elif r['action'] != 'remove' and exceed(row):
            total = [a + b for a, b in zip(row['actual'], row['reserved'])]
            failures[group] = 'DEFECT_LIMIT' if any(l < b and t > l for t,l,b in zip(total,row['limit'],row['base'])) else 'CAPACITY_EXCEEDED'
    if failures:
        raise Reject(next(iter(failures.values())), evidence, failures=failures, capacity=capacity)
    if r['action'] == 'remove':
        guard_detach(s, r)
    else:
        check_batch_dispatch(s, r, c['at'])
    p = s.new('mount_permit', c['id'], {'request':r['id'], 'state':'active', 'from':c['at'],
                                      'until':until, 'evidence':sorted(set(evidence))})
    r = s.put('request', r['id'], dict(r, reserved=r['action'] != 'remove', state='reserved', permit=p['id']))
    sync_batches(s)
    return decision(evidence=evidence, object=r, permit=p, capacity=capacity)


def authorization(s, r, permit, at):
    p = s.get('mount_permit', permit)
    if r.get('permit') != permit or r['state'] != 'reserved' or p['state'] != 'active' or not covers(p, at):
        raise Reject('INSTALL_PERMIT_INACTIVE', [r['id'], permit, *p['evidence'], *r.get('evidence', [])])
    capacity, evidence = load(s, at)
    for group in groups(r):
        row = capacity[group]
        if row['limit'] is None or (r['action'] != 'remove' and exceed(row)):
            raise Reject('INSTALL_CAPACITY_CHANGED', [permit, *evidence, *row['evidence']])
    return p


def start(s, c):
    from .crew import work_authorization
    r = s.expect('request', c['request'], c['revision'])
    if c['at'] < s.now:
        raise Reject('BACKDATED_AUTHORIZATION', [r['id']])
    p = authorization(s, r, c['permit'], c['at'])
    crew = s.expect('job', c['job'], c['job_revision'])
    evidence = work_authorization(s, crew, c['actor'], c['at'], r['id'], p['id'])
    if any(o['request'] == r['id'] and o['state'] == 'open' for o in s.all('start')):
        raise Reject('START_ALREADY_OPEN', [r['id']])
    generation = (r['target'] if r['action'] == 'remove' else c['generation'])
    if r['action'] != 'remove' and (any(o['generation'] == generation and o['action'] != 'remove' for o in s.all('start'))
                                   or any(d['id'] == generation for d in s.all('device'))):
        raise Reject('GENERATION_USED', [generation])
    o = s.new('start', c['id'], dict(request=r['id'], generation=generation, action=r['action'],
              bracket=r['bracket'], job=crew['id'], permit=p['id'], actor=c['actor'], at=c['at'],
              state='open', evidence=sorted(set([*evidence, *p['evidence'], p['id'], crew['id']]))))
    return decision(evidence=o['evidence'], object=o)


def config(s, device, state, receipt):
    bracket = s.get('bracket', device['bracket'])
    key = receipt['id']
    mounted = {d['id']:d['state'] for d in s.all('device') if d['bracket'] == bracket['id'] and d['state'] != 'removed'}
    if state == 'removed':
        mounted.pop(device['id'], None)
    else:
        mounted[device['id']] = state
    s.new('config', key, dict(previous=bracket.get('config'), bracket=bracket['id'], generation=device['id'],
                              state=state, mounted=mounted, at=receipt['at'], evidence=[receipt['evidence_id']]))
    s.put('bracket', bracket['id'], dict(bracket, config=key))
    return s.put('device', device['id'], dict(device, state=state, config=key))


def apply_acceptance(s, rec, device):
    if rec['at'] < device['fixed_at'] or device['state'] != 'fixed':
        reason = 'OCCURRENCE_ORDER' if rec['at'] < device['fixed_at'] else 'DEVICE_NOT_FIXED'
        s.put('receipt', rec['id'], dict(rec, state='isolated', reason=reason))
        return reason
    config(s, device, 'accepted', rec)
    s.put('receipt', rec['id'], dict(rec, state='applied', reason='OK'))
    return 'OK'


def receipt(s, c):
    o = s.get('start', c['start'])
    r = s.get('request', o['request'])
    if c['action'] not in ('fix','accept','detach','not-installed'):
        raise ValueError('invalid receipt action')
    if not isinstance(c['evidence'], str) or not c['evidence']:
        raise ValueError('receipt evidence required')
    rec = s.new('receipt', c['id'], dict(start=o['id'], generation=c['generation'], bracket=c['bracket'],
                at=c['at'], action=c['action'], actor=c['actor'], evidence_id=c['evidence'], state='pending'))
    evidence = [o['id'], c['evidence'], *o['evidence']]
    reason = None
    if (c['generation'], c['bracket']) != (o['generation'], o['bracket']):
        reason = 'RECEIPT_TARGET_MISMATCH'
    elif c['at'] < o['at']:
        reason = 'OCCURRENCE_ORDER'
    elif (o['action'] == 'remove') != (c['action'] == 'detach'):
        reason = 'RECEIPT_ACTION_MISMATCH'
    elif o['state'] != 'open' and not (o['state'] == 'fixed' and c['action'] == 'accept'):
        reason = 'START_SETTLED'
    if reason:
        obj = s.put('receipt', rec['id'], dict(rec, state='isolated', reason=reason))
        return decision(reason, evidence, object=obj)
    action = c['action']
    if action == 'accept':
        if o['state'] == 'fixed':
            reason = apply_acceptance(s, rec, s.get('device', o['generation']))
            sync_batches(s)
            return decision(reason, evidence, object=s.get('receipt', rec['id']))
        return decision(evidence=evidence, object=rec)
    if action == 'fix':
        permit = s.get('mount_permit', o['permit'])
        job = s.get('job', o['job'])
        device = config(s, dict(r, id=o['generation'], fixed_at=rec['at'],
                        stop_pending=(permit['state'] != 'active' or job['state'] != 'active' or
                                      not covers(permit, s.now) or not covers(job, s.now))), 'fixed', rec)
        s.put('start', o['id'], dict(o, state='fixed'))
        for pending in sorted(s.all('receipt'), key=lambda x: (x['at'],x['revision'],x['id'])):
            if pending['start'] == o['id'] and pending['action'] == 'accept' and pending['state'] == 'pending':
                apply_acceptance(s, pending, s.get('device', device['id']))
        from .structure import sync_responsibilities
        sync_responsibilities(s)
    else:
        if action == 'detach':
            target = s.get('device', o['generation'])
            if target['state'] == 'removed' or target['bracket'] != o['bracket'] or c['at'] < target['fixed_at']:
                obj = s.put('receipt', rec['id'], dict(rec, state='isolated', reason='DETACH_TARGET_INVALID'))
                return decision('DETACH_TARGET_INVALID', evidence, object=obj)
            config(s, target, 'removed', rec)
            from .structure import sync_responsibilities
            sync_responsibilities(s)
        s.put('start', o['id'], dict(o, state='settled'))
        for pending in s.all('receipt'):
            if pending['start'] == o['id'] and pending['id'] != rec['id'] and pending['state'] == 'pending':
                s.put('receipt', pending['id'], dict(pending, state='isolated', reason='START_SETTLED'))
    s.put('request', r['id'], dict(r, state='withdrawn' if action == 'not-installed' else 'completed', reserved=False))
    permit = s.get('mount_permit', o['permit'])
    s.put('mount_permit', permit['id'], dict(permit, state='settled'))
    obj = s.put('receipt', rec['id'], dict(rec, state='applied', reason='OK'))
    return decision(evidence=evidence, object=obj, capacity=reconcile(s, rec['id']))


def withdraw(s, c):
    r = s.expect('request', c['request'], c['revision'])
    if r['applicant'] != c['actor'] or r['state'] in ('completed','withdrawn'):
        raise Reject('WITHDRAW_NOT_ALLOWED', [r['id']])
    if any(r['id'] in b['requests'] for b in approved_batches(s)):
        raise Reject('BATCH_MEMBER_ACTIVE', [r['id']])
    open_starts = [o['id'] for o in s.all('start') if o['request'] == r['id'] and o['state'] == 'open']
    obj = s.put('request', r['id'], dict(r, state='withdrawn', reserved=bool(open_starts) and r['reserved']))
    if r.get('permit'):
        p = s.get('mount_permit', r['permit'])
        s.put('mount_permit', p['id'], dict(p, state='withdrawn'))
    return decision(evidence=[r['id'], *open_starts], object=obj, capacity=reconcile(s, c['id']))
