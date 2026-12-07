"""Individual movement, shared rescue reservations, and command handoff."""
from collections import deque

from .capacity import covers, exceed, groups, load, reconcile, weather as effective_weather
from .store import Reject, decision, instant, integer


def qualification(s, person, role, band, at, until=None):
    records = [q for q in s.all('qualification') if q['person'] == person and q['role'] == role]
    valid = [q['id'] for q in records if band in q['bands'] and covers(q, at) and
             (until is None or until <= instant(q['until']))]
    if not valid:
        raise Reject('QUALIFICATION_REQUIRED', [person, *[q['id'] for q in records]], role=role, band=band)
    return valid


def positions(s, job):
    return [p for p in s.all('position') if p['job'] == job['id'] and p['node'] != 'ground']


def retained(s, job, at):
    return bool(positions(s, job)) or (job['state'] in ('active','paused') and covers(job, at))


def active_evacuation(s, job):
    orders = [o for o in s.all('evacuation') if o['job'] == job['id'] and o['state'] == 'active']
    return orders[-1] if orders else None


def evacuation_edges(s, role, band):
    return [e for e in s.all('edge') if e.get('evacuation', False)
            and role in e['roles'] and band in e['bands']]


def evacuation_plan(s, job, band, movers, locations=None, channels=None):
    """Search a complete descent for every crew member still on the tower.

    Personnel of other jobs participate only as stationary occupancy: the
    planner never moves them and never assumes they will make room. Ordinary
    work edges are not part of the evacuation graph.
    """
    current = {p['person']: p for p in positions(s, job)}
    if locations is None:
        locations = {person: pos['node'] for person, pos in current.items()}
    if channels is None:
        channels = {person: pos['channel'] for person, pos in current.items()}
    tower = [p for p in s.all('position') if p['node'] != 'ground' and p['job'] != job['id']]
    static_nodes = {p['node'] for p in tower}
    static_channels = [p['channel'] for p in tower if p['channel']]
    edges = evacuation_edges(s, job['role'], band)
    start = tuple(locations[person] for person in movers)
    goals = tuple('ground' for _ in movers)
    queue = deque([(start, tuple(channels[person] for person in movers), ())])
    seen = set()
    while queue:
        nodes, held, steps = queue.popleft()
        if nodes == goals:
            return list(steps)
        key = (nodes, held)
        if key in seen:
            continue
        seen.add(key)
        node_at = dict(zip(movers, nodes))
        for index, person in enumerate(movers):
            source = node_at[person]
            if source == 'ground':
                continue
            for e in edges:
                if e['source'] != source:
                    continue
                target = e['target']
                occupied = static_nodes | {n for j, n in enumerate(nodes) if j != index and n != 'ground'}
                if target != 'ground' and target in occupied:
                    continue
                if any(n in occupied for n in e.get('clear', [])):
                    continue
                channel = e.get('channel')
                if channel:
                    others = static_channels.count(channel)
                    others += sum(1 for j, ch in enumerate(held) if j != index and ch == channel)
                    if others >= e['capacity']:
                        continue
                next_nodes = list(nodes)
                next_nodes[index] = target
                next_held = list(held)
                next_held[index] = channel
                queue.append((tuple(next_nodes), tuple(next_held),
                              steps + ({'person': person, 'source': source, 'target': target,
                                        'edge': e['id']},)))
    return None


def planned_after(s, job, band, order, locations, channels):
    movers = sorted(p for p, node in locations.items() if node != 'ground')
    if not movers:
        return []
    return evacuation_plan(s, job, band, movers, locations, channels)


def current_weather(s, order=None):
    try:
        band, evidence = effective_weather(s, s.now)
    except Reject as exc:
        raise Reject('RESCUE_WAIT_WEATHER',
                     [*([order['id']] if order else []), *exc.result['evidence']],
                     **({'order': order['id']} if order else {})) from None
    return band, evidence


def order_weather_current(order, band, evidence):
    return order['band'] == band['id'] and sorted(order['weather']) == sorted(evidence)


def ensure_order_weather(order, band, evidence):
    if not order_weather_current(order, band, evidence):
        raise Reject('RESCUE_WAIT_WEATHER', [order['id'], *evidence], order=order['id'])
    return [order['id'], *evidence]


def edge_for(s, source, target, role, band, evacuation=False):
    s.get('node',source)
    s.get('node',target)
    edges = [e for e in s.all('edge') if e['source'] == source and e['target'] == target and
             e.get('evacuation', False) == evacuation]
    for edge in edges:
        if role in edge['roles'] and band in edge['bands']:
            return edge
    raise Reject('RESCUE_WAIT_ROUTE' if evacuation else 'ROUTE_UNAVAILABLE', [e['id'] for e in edges],
                 source=source, target=target)


def conflicts(s, job, at, route=()):
    layer = {job['layer']}
    impact = set(job['impact'])
    footprint = layer | impact | (set(route) - {'ground'})
    shared = []
    for other in s.all('job'):
        if other['id'] == job['id'] or not retained(s, other, at):
            continue
        other_zone = {other['layer'], *other['impact']}
        actual = {p['node'] for p in positions(s, other)}
        if footprint & other_zone or footprint & actual:
            raise Reject('ISOLATION_CONFLICT', [other['id'], job['id']], nodes=sorted((footprint & other_zone) | (footprint & actual)))
        if job['rescue'] == other['rescue']:
            shared.append(other['id'])
    rescue = s.get('rescue', job['rescue'])
    if len(shared) >= rescue['capacity']:
        raise Reject('RESCUE_CAPACITY', [rescue['id'], *shared])
    return [rescue['id']]


def installation(s, job, at, completed=False):
    if job['process'] == 'survey':
        return []
    from .mount import authorization
    request = s.get('request', job['request'])
    if completed and request['state'] == 'completed':
        capacity, evidence = load(s,at)
        for group in sorted(groups(request)):
            row = capacity[group]
            if exceed(row,False) or row['limit'] != row['base']:
                raise Reject('STRUCTURE_RESTRICTION',[request['id'], *evidence, *row['evidence']])
        return [request['id'], job['mount_permit'], *evidence]
    p = authorization(s, request, job['mount_permit'], at)
    return [p['id'], *p['evidence']]


def active(job, at):
    if job['state'] != 'active' or not covers(job, at):
        raise Reject('JOB_INACTIVE', [job['id'], *job['evidence']], state=job['state'])


def permit(s, c):
    if c['at'] < s.now:
        raise Reject('BACKDATED_AUTHORIZATION')
    plan = s.get('plan', c['plan'])
    band, evidence = effective_weather(s, c['at'])
    until = instant(c['until'])
    if until <= c['at']:
        raise ValueError('empty permit window')
    key = c.get('job', c['id'])
    previous = s.expect('job', key, c['revision']) if 'job' in c else None
    if previous and previous['plan'] != plan['id']:
        raise Reject('PLAN_CHANGED', [key, plan['id']])
    if previous and c['actor'] != previous['leader']:
        raise Reject('LEADER_REQUIRED', [key, previous['leader']])
    leader = previous['leader'] if previous else c['leader']
    crew = previous['crew'] if previous else c['crew']
    if not crew or len(set(crew)) != len(crew):
        raise ValueError('crew must contain distinct personnel')
    job = dict(plan, id=key, plan=plan['id'], leader=leader, crew=crew, state='active', license=c['id'],
               request=c.get('request'), mount_permit=c.get('mount_permit'), **{'from':c['at'], 'until':until})
    if previous and job['request'] != previous['request']:
        unfinished = [o['id'] for o in s.all('start') if o['job'] == key and o['state'] == 'open']
        if positions(s,previous) or unfinished:
            raise Reject('UNFINISHED_JOB', [key,*unfinished])
    route = plan['route']
    if not route or route[0] != 'ground' or route[-1] != plan['layer']:
        raise Reject('PLAN_ROUTE_INVALID', [plan['id']])
    if band['id'] not in plan['bands']:
        raise Reject('WORK_BAND_UNAVAILABLE', evidence + [plan['id']])
    evidence += qualification(s, leader, 'leader', band['id'], c['at'], until)
    for person in crew:
        evidence += qualification(s, person, plan['role'], band['id'], c['at'], until)
    evidence += [edge_for(s,a,b,plan['role'],band['id'])['id'] for a,b in zip(route,route[1:])]
    if job['process'] == 'install':
        request = s.get('request', job['request'])
        bracket = s.get('bracket', request['bracket'])
        if bracket.get('layer') != job['layer']:
            raise Reject('WORK_LAYER_MISMATCH', [request['id'], bracket['id'], plan['id']])
    evidence += installation(s, job, c['at'], completed=bool(previous))
    evidence += conflicts(s, job, c['at'], route)
    obj = s.put('job', key, dict(job, evidence=sorted(set(evidence)))) if previous else s.new('job', key, dict(job, evidence=sorted(set(evidence))))
    s.new('crew_permit', c['id'], dict(obj, job=key))
    return decision(evidence=[c['id'], plan['id'], *evidence], object=obj)


def on_job(s, c):
    return s.expect('job', c['job'], c['revision'])


def position_key(job, person):
    from .store import encode
    return encode([job, person])


def enter(s, c):
    job = on_job(s,c)
    active(job, s.now)
    if c['at'] < s.now:
        raise Reject('BACKDATED_AUTHORIZATION',[job['id']])
    person = c['person']
    if person not in job['crew'] or any(p['person'] == person and p['node'] != 'ground' for p in s.all('position')):
        raise Reject('PERSON_NOT_AVAILABLE', [person, job['id']])
    band, evidence = effective_weather(s,s.now)
    if band['id'] not in job['bands']:
        raise Reject('WORK_BAND_UNAVAILABLE', evidence + [job['id']])
    route = job['route']
    if len(route) < 2:
        raise Reject('PLAN_ROUTE_INVALID', [job['plan']])
    evidence += qualification(s,person,job['role'],band['id'],s.now)
    evidence += installation(s,job,s.now)
    evidence += conflicts(s,job,s.now,route)
    evidence += [edge_for(s,a,b,job['role'],band['id'])['id'] for a,b in zip(route,route[1:])]
    obj = s.put('position', position_key(job['id'],person), dict(job=job['id'], person=person, node=route[1],
                channel=None, mode='work', at=c['at']))
    return decision(evidence=[job['id'], *evidence], object=obj)


def move(s, c):
    job = on_job(s,c)
    pos = s.expect('position', position_key(job['id'],c['person']),c['position_revision'])
    if pos['node'] != c['source'] or pos['node'] == 'ground' or c['target'] == 'ground' or c['at'] < pos['at']:
        raise Reject('POSITION_MISMATCH', [pos['id']], object=pos)
    evacuation = c.get('evacuate', False)
    order = active_evacuation(s, job)
    if not evacuation:
        active(job,s.now)
        if c['at'] < s.now:
            raise Reject('BACKDATED_AUTHORIZATION',[job['id']])
    band, weather_ids = current_weather(s, order) if evacuation else effective_weather(s,s.now)
    evidence = [*weather_ids]
    e = edge_for(s,c['source'],c['target'],job['role'],band['id'],evacuation)
    evidence.append(e['id'])
    channel = e.get('channel')
    if evacuation:
        others = [p for p in s.all('position') if p['id'] != pos['id'] and p['node'] != 'ground']
        blocking = [p['id'] for p in others if p['node'] in e.get('clear', [])]
        if blocking:
            raise Reject('EVACUATION_AREA_OCCUPIED', evidence + blocking, object=pos)
        if channel and sum(p['channel'] == channel for p in others) >= e['capacity']:
            raise Reject('EVACUATION_CHANNEL_FULL', evidence, object=pos)
        if order:
            ensure_order_weather(order, band, weather_ids)
    else:
        if c['target'] not in job['route'] or band['id'] not in job['bands']:
            raise Reject('WORK_ROUTE_MISMATCH', evidence + [job['id']])
        evidence += qualification(s,pos['person'],job['role'],band['id'],s.now)
        evidence += conflicts(s,job,s.now,[c['target']])
        evidence += installation(s,job,s.now,completed=True)
    obj = s.put('position', pos['id'], dict(pos,node=c['target'], channel=channel, at=c['at'],
                                           mode='evacuation' if evacuation else 'work'))
    remaining = None
    if order:
        locations = {p['person']: p['node'] for p in positions(s, job)}
        held = {p['person']: p['channel'] for p in positions(s, job)}
        remaining = planned_after(s, job, band['id'], order, locations, held)
        if remaining is None:
            raise Reject('RESCUE_WAIT_ORDER', [order['id'], e['id']], object=pos)
        s.put('evacuation', order['id'], dict(order, remaining=remaining))
    return decision(evidence=evidence, object=obj,
                    **({'order': order['id'], 'remaining': remaining} if order else {}))


def exit(s, c):
    job = on_job(s,c)
    pos = s.expect('position',position_key(job['id'],c['person']),c['position_revision'])
    if pos['node'] == 'ground' or c['at'] < pos['at'] or not c['evidence']:
        raise Reject('GROUND_CONFIRMATION_INVALID', [pos['id']])
    order = active_evacuation(s, job)
    evac = bool(order) or job['state'] != 'active' or not covers(job,s.now) or pos['mode'] == 'evacuation'
    band, evidence = current_weather(s, order) if evac else effective_weather(s,s.now)
    e = edge_for(s,pos['node'],'ground',job['role'],band['id'],evac)
    blockers = [p['id'] for p in s.all('position') if p['id'] != pos['id'] and p['node'] in e.get('clear',[])]
    if blockers:
        raise Reject('EVACUATION_AREA_OCCUPIED', [e['id'], *blockers], object=pos)
    channel = e.get('channel')
    if channel and sum(p['id'] != pos['id'] and p['channel'] == channel for p in s.all('position')) >= e['capacity']:
        raise Reject('EVACUATION_CHANNEL_FULL', [e['id']], object=pos)
    obj = s.put('position',pos['id'],dict(pos,node='ground',channel=None,at=c['at'],evidence=c['evidence']))
    remaining = None
    if order:
        ensure_order_weather(order, band, evidence)
        locations = {p['person']: p['node'] for p in positions(s, job)}
        held = {p['person']: p['channel'] for p in positions(s, job)}
        remaining = planned_after(s, job, band['id'], order, locations, held)
        if remaining is None:
            raise Reject('RESCUE_WAIT_ORDER', [order['id'], e['id']], object=pos)
        state = 'completed' if not remaining else 'active'
        s.put('evacuation', order['id'], dict(order, state=state, remaining=remaining))
    if not positions(s,job):
        s.put('job',job['id'],dict(job,state='closed'))
    return decision(evidence=[e['id'], c['evidence'], *evidence], object=obj,
                    **({'order': order['id'], 'remaining': remaining} if order else {}))


def evacuation(s, c):
    job = on_job(s, c)
    if c['actor'] != job['leader']:
        raise Reject('LEADER_REQUIRED', [job['leader']])
    if job['state'] != 'paused':
        raise Reject('JOB_NOT_PAUSED', [job['id']], state=job['state'])
    if not positions(s, job):
        raise Reject('NO_PERSON_ON_TOWER', [job['id']])
    band, evidence = current_weather(s)
    previous = active_evacuation(s, job)
    if previous:
        s.put('evacuation', previous['id'], dict(previous, state='superseded'))
    locations = {p['person']: p['node'] for p in positions(s, job)}
    held = {p['person']: p['channel'] for p in positions(s, job)}
    movers = sorted(locations)
    sequence = evacuation_plan(s, job, band['id'], movers, locations, held)
    if sequence is None:
        raise Reject('RESCUE_WAIT_ORDER', [job['id'], *evidence])
    order = s.new('evacuation', c['id'], dict(
        job=job['id'], leader=c['actor'], state='active', band=band['id'], weather=evidence,
        sequence=sequence, remaining=sequence, opened_at=c['at']))
    s.put('job', job['id'], dict(job, evacuation=c['id']))
    return decision(evidence=[job['id'], c['id'], *evidence, *(step['edge'] for step in sequence)],
                    object=order, sequence=sequence, remaining=sequence)


def weather(s, c):
    s.get('band',c['band'])
    start, end = instant(c['from']), instant(c['until'])
    if start >= end:
        raise ValueError('empty weather window')
    old = c.get('replaces')
    if old:
        s.expect('weather',old,c['replaces_revision'])
        if any(r.get('replaces') == old for r in s.all('weather')):
            raise Reject('WEATHER_ALREADY_REPLACED', [old])
    obj = s.new('weather',c['id'],dict(band=c['band'],until=end,priority=integer(c.get('priority',0)),replaces=old,**{'from':start}))
    return decision(evidence=[c['id'], *([old] if old else [])], object=obj, capacity=reconcile(s,c['id'],weather_changed=True))


def reconsider(s, evidence, affected, weather_changed):
    for job in s.all('job'):
        if job['state'] != 'active':
            continue
        try:
            band, ids = effective_weather(s,s.now)
            if band['id'] not in job['bands']:
                raise Reject('WORK_BAND_UNAVAILABLE',ids)
            if weather_changed and retained(s,job,s.now):
                for person in job['crew']:
                    qualification(s,person,job['role'],band['id'],s.now)
                qualification(s,job['leader'],'leader',band['id'],s.now)
                for a,b in zip(job['route'],job['route'][1:]):
                    edge_for(s,a,b,job['role'],band['id'])
            if job['process'] == 'install':
                r = s.get('request',job['request'])
                if groups(r) & affected:
                    raise Reject('STRUCTURE_RESTRICTION',evidence)
                installation(s,job,s.now,completed=True)
        except Reject as exc:
            ids = sorted(set([*evidence,*exc.result['evidence']]))
            s.put('job',job['id'],dict(job,state='paused',evidence=ids,pause_reason=exc.result['reason']))


def snapshot(s, job):
    entries = {f'job/{job["id"]}':job['revision'], f'rescue/{job["rescue"]}':s.get('rescue',job['rescue'])['revision']}
    start_ids = set()
    relevant = set(s.get('segment',segment)['group'] for segment in job.get('segments',[]))
    if job['process'] == 'install':
        r = s.get('request',job['request'])
        entries[f'request/{r["id"]}'] = r['revision']
        relevant |= groups(r)
    for o in s.all('start'):
        if o['job'] == job['id']:
            start_ids.add(o['generation'])
            entries[f'start/{o["id"]}'] = o['revision']
    for kind in ('position','device','defect'):
        for obj in s.all(kind):
            if ((kind == 'position' and obj['job'] == job['id']) or
                (kind == 'device' and obj['id'] in start_ids) or
                (kind == 'defect' and relevant.intersection(obj['limits']))):
                entries[f'{kind}/{obj["id"]}'] = obj['revision']
    return entries


def handoff(s,c):
    job = s.get('job',c['job']) if c['action'] == 'sign' else on_job(s,c)
    if not retained(s,job,s.now):
        raise Reject('NO_RETAINED_JOB', [job['id']])
    current = snapshot(s,job)
    if c['action'] == 'propose':
        if c['actor'] != job['leader']:
            raise Reject('LEADER_REQUIRED',[job['leader']])
        until = instant(c['until'])
        if until <= s.now:
            raise ValueError('empty handoff window')
        obj = s.new('handoff',c['id'],dict(job=job['id'],outgoing=job['leader'],incoming=c['incoming'],
                    until=until,snapshot=current,state='proposed'))
        return decision(evidence=[job['id'],*current],object=obj)
    if c['action'] != 'sign':
        raise ValueError('invalid handoff action')
    p = s.expect('handoff',c['proposal'],c['proposal_revision'])
    if p['job'] != job['id'] or p['incoming'] != c['actor'] or p['state'] != 'proposed':
        raise Reject('HANDOFF_MISMATCH',[p['id'],job['id']])
    stale = sorted(k for k in current.keys() | p['snapshot'].keys() if current.get(k) != p['snapshot'].get(k))
    if stale:
        raise Reject('HANDOFF_STALE',[p['id'],job['id'],*stale],stale=stale,leader=job['leader'])
    if job['revision'] != c['revision']:
        raise Reject('STALE_VERSION',[job['id']],revision=job['revision'])
    if s.now >= p['until']:
        raise Reject('HANDOFF_WINDOW_EXPIRED',[p['id']])
    band,evidence = effective_weather(s,s.now)
    evidence += qualification(s,c['actor'],'leader',band['id'],s.now,p['until'])
    evidence += conflicts(s,job,s.now)
    obj = s.put('job',job['id'],dict(job,leader=c['actor']))
    s.put('handoff',p['id'],dict(p,state='signed',signed_at=c['at']))
    return decision(evidence=[p['id'],job['id'],*evidence],object=obj)


def work_authorization(s,job,actor,at,request,permit):
    active(job,at)
    if job['process'] != 'install' or (request,permit) != (job['request'],job['mount_permit']):
        raise Reject('JOB_REQUEST_MISMATCH',[job['id'],request,permit])
    if not any(p['person'] == actor and p['node'] == job['layer'] and p['mode'] == 'work' for p in positions(s,job)):
        raise Reject('WORKER_NOT_AT_LAYER',[job['id'],actor])
    band,evidence = effective_weather(s,at)
    if band['id'] not in job['bands']:
        raise Reject('WORK_BAND_UNAVAILABLE',evidence)
    return [job['license'], *evidence, *qualification(s,actor,job['role'],band['id'],at), *conflicts(s,job,at)]
