"""Reservations and physical attachment generations."""
from .capacity import exceed, groups, load, reconcile, weather, covers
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
    p = s.new('mount_permit', c['id'], {'request':r['id'], 'state':'active', 'from':c['at'],
                                      'until':until, 'evidence':sorted(set(evidence))})
    r = s.put('request', r['id'], dict(r, reserved=r['action'] != 'remove', state='reserved', permit=p['id']))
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
        from .ground import tail_for_start
        ground_tail = tail_for_start(s, o['id'], o['generation'])
        if o['state'] == 'fixed':
            if ground_tail is not None:
                # Ground tail work: the acceptance fact and its real occurrence
                # time are recorded, but the acceptance configuration can only be
                # produced when the current holder signs it out explicitly.
                return decision(evidence=evidence, object=rec)
            reason = apply_acceptance(s, rec, s.get('device', o['generation']))
            return decision(reason, evidence, object=s.get('receipt', rec['id']))
        return decision(evidence=evidence, object=rec)
    if action == 'fix':
        permit = s.get('mount_permit', o['permit'])
        job = s.get('job', o['job'])
        device = config(s, dict(r, id=o['generation'], fixed_at=rec['at'],
                        stop_pending=(permit['state'] != 'active' or job['state'] != 'active' or
                                      not covers(permit, s.now) or not covers(job, s.now))), 'fixed', rec)
        s.put('start', o['id'], dict(o, state='fixed'))
        from .ground import tail_for_start
        ground_tail = tail_for_start(s, o['id'], o['generation'])
        if ground_tail is None:
            for pending in sorted(s.all('receipt'), key=lambda x: (x['at'],x['revision'],x['id'])):
                if pending['start'] == o['id'] and pending['action'] == 'accept' and pending['state'] == 'pending':
                    apply_acceptance(s, pending, s.get('device', device['id']))
        # With ground tail work open, an earlier acceptance receipt stays
        # pending as signing material: only the ground holder can close it out.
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
    if action in ('not-installed', 'detach'):
        # A not-installed receipt releases the reservation as before and closes
        # the ground tail at the same time; the obligation no longer exists.
        from .ground import settle_on_receipt
        settle_on_receipt(s, o['id'], o['generation'], rec)
    return decision(evidence=evidence, object=obj, capacity=reconcile(s, rec['id']))


def withdraw(s, c):
    r = s.expect('request', c['request'], c['revision'])
    if r['applicant'] != c['actor'] or r['state'] in ('completed','withdrawn'):
        raise Reject('WITHDRAW_NOT_ALLOWED', [r['id']])
    open_starts = [o['id'] for o in s.all('start') if o['request'] == r['id'] and o['state'] == 'open']
    obj = s.put('request', r['id'], dict(r, state='withdrawn', reserved=bool(open_starts) and r['reserved']))
    if r.get('permit'):
        p = s.get('mount_permit', r['permit'])
        s.put('mount_permit', p['id'], dict(p, state='withdrawn'))
    return decision(evidence=[r['id'], *open_starts], object=obj, capacity=reconcile(s, c['id']))
