"""Component material lineage, inspection evidence, and operator obligations."""
from .capacity import groups, reconcile
from .store import Reject, decision, integer


def responsibility_key(*parts):
    from .store import encode
    return encode(parts)


def sync_responsibilities(s):
    devices = {d['id']:d for d in s.all('device')}
    responsibilities = {r['id']:r for r in s.all('responsibility')}
    for r in responsibilities.values():
        device = devices.get(r['generation'])
        if r['type'] == 'review' and r['state'] == 'open' and device and device['state'] == 'removed':
            s.put('responsibility',r['id'],dict(r,state='removed',evidence=[*r['evidence'],device['config']]))
    for d in s.all('defect'):
        if d['at'] > s.now:
            continue
        for device in devices.values():
            if not groups(device).intersection(d['limits']):
                continue
            key = responsibility_key('repair',d['id'],device['id'])
            state = ('removed' if device['state'] == 'removed' else
                     'closed' if d['state'] == 'released' else 'open')
            old = responsibilities.get(key)
            if state != 'open' and not old:
                continue
            if old is None or old['state'] != state:
                s.put('responsibility',key,dict(type='repair',defect=d['id'],generation=device['id'],
                      operator=device['operator'],state=state, evidence=[d['id'],device['config'],*d.get('proofs',[])]))


def defect(s,c):
    key = c.get('defect', c['id'])
    if c.get('action','discover') == 'restrict':
        d = s.expect('defect',key,c['revision'])
        if d['state'] not in ('discovered','restricted','awaiting','restricted_again'):
            raise Reject('DEFECT_TRANSITION',[key])
        obj = s.put('defect',key,dict(d,state='restricted'))
    else:
        if c.get('action','discover') != 'discover' or c['type'] not in ('corrosion','connection'):
            raise ValueError('invalid defect type or action')
        components = {}
        limits = {}
        if not c['components'] or not c['evidence']:
            raise ValueError('components and observation required')
        for cid, version in c['components'].items():
            component = s.get('component',cid)
            if component['version'] != version:
                raise Reject('COMPONENT_VERSION_MISMATCH',[cid,version,component['version']])
            components[cid] = version
            for group, fallback in component['conservative'].items():
                proposed = c.get('limits',{}).get(group,fallback)
                if len(proposed) != 2:
                    raise ValueError('limit must contain weight and wind')
                limit = [min(integer(value), bound) for value,bound in zip(proposed,fallback)]
                limits[group] = list(map(min,zip(limits.get(group,limit),limit)))
        identity = (c['type'],components,c['evidence'])
        for old in s.all('defect'):
            if (old['type'],old['components'],old['observation']) == identity:
                return decision(evidence=[old['id'],old['observation']],object=old)
        obj = s.new('defect',key,dict(type=c['type'],components=components,observation=c['evidence'],
                    limits=limits,state='discovered',at=c['at'],proofs=[],hard=c.get('hard',True)))
    sync_responsibilities(s)
    return decision(evidence=[key,obj['observation'],*obj['components']],object=obj,
                    capacity=reconcile(s,key,obj['limits']))


def reinforce(s,c):
    action = c['action']
    d = s.get('defect',c['defect'])
    if action == 'open':
        if d['state'] == 'released':
            raise Reject('DEFECT_ALREADY_RELEASED',[d['id']])
        if not c['components'] or not set(c['components']).issubset(d['components']):
            raise Reject('ORDER_SCOPE_MISMATCH',[d['id']])
        obj = s.new('order',c['id'],dict(defect=d['id'],components=c['components'],opened=c['at'],state='open',materials={}))
        return decision(evidence=[d['id']],object=obj)
    o = s.expect('order',c['order'],c['revision'])
    if o['defect'] != d['id'] or c['at'] < o['opened']:
        raise Reject('ORDER_MISMATCH',[o['id'],d['id']])
    if action == 'install':
        cid = c['component']
        part = s.get('component',cid)
        if o['state'] != 'open' or cid not in o['components'] or cid in o['materials']:
            raise Reject('MATERIAL_NOT_EXPECTED',[o['id'],cid])
        if part['version'] != c['previous'] or c['at'] < part.get('installed',''):
            raise Reject('COMPONENT_VERSION_MISMATCH',[cid,part['version']])
        if not c['batch'] or not c['evidence']:
            raise ValueError('batch and material evidence required')
        if c['batch'] not in {b['id'] for b in s.all('batch')}:
            s.new('batch',c['batch'],dict(first_receipt=c['id']))
        obj = s.new('material',c['id'],dict(order=o['id'],defect=d['id'],component=cid,batch=c['batch'],
                    previous=part['version'],version=c['id'],installer=c['actor'],at=c['at'], evidence_id=c['evidence']))
        s.put('component',cid,dict(part,version=c['id'],installed=c['at'],material=c['id']))
        s.put('order',o['id'],dict(o,materials=dict(o['materials'],**{cid:c['id']})))
        invalidate_proofs(s,c['id'])
        changed = refresh_defects(s,c['id']) | set(part['conservative'])
        sync_responsibilities(s)
        return decision(evidence=[o['id'],cid,c['batch'],c['evidence']],object=obj,capacity=reconcile(s,c['id'],changed))
    if action == 'close':
        if o['state'] != 'open' or set(o['materials']) != set(o['components']):
            raise Reject('MATERIALS_INCOMPLETE',[o['id']])
        if any(s.get('material',m)['at'] > c['at'] for m in o['materials'].values()):
            raise Reject('OCCURRENCE_ORDER',[o['id'],*o['materials'].values()])
        obj = s.put('order',o['id'],dict(o,state='closed',closed_at=c['at']))
    elif action == 'candidate':
        if o['state'] != 'closed' or c['at'] < o['closed_at']:
            raise Reject('ORDER_NOT_CLOSED',[o['id']])
        obj = s.put('order',o['id'],dict(o,state='awaiting',candidate_at=c['at']))
        if d['state'] != 'released':
            s.put('defect',d['id'],dict(d,state='awaiting'))
    else:
        raise ValueError('invalid reinforcement action')
    return decision(evidence=[d['id'],*o['materials'].values()],object=obj)


def proof_valid(s,p):
    if p['state'] != 'valid':
        return False
    for cid, version in p['components'].items():
        if s.get('component',cid)['version'] != version:
            return False
    return all(s.get('inspection',i)['state'] == 'valid' for i in p.get('inspections',[]))


def invalidate_proofs(s,cause):
    for p in s.all('proof'):
        if p['state'] != 'valid' or proof_valid(s,p):
            continue
        s.put('proof',p['id'],dict(p,state='invalid',invalidated_by=cause))
        for h in s.all('delivery'):
            if h['proof'] != p['id'] or h['state'] != 'accepted':
                continue
            s.put('delivery',h['id'],dict(h,state='review',evidence=[p['id'],cause,h['original']]))
            key = responsibility_key('review',h['generation'],cause)
            device = s.get('device',h['generation'])
            state = 'removed' if device['state'] == 'removed' else 'open'
            s.new('responsibility',key,dict(type='review',generation=h['generation'],delivery=h['id'],
                   operator=h['operator'],state=state,evidence=[p['id'],cause,h['original'],device['config']]))


def refresh_defects(s,cause):
    changed = set()
    for d in s.all('defect'):
        if d['state'] == 'released' and not any(proof_valid(s,s.get('proof',p)) for p in d['proofs']):
            s.put('defect',d['id'],dict(d,state='restricted_again',restriction_evidence=cause))
            changed.update(d['limits'])
    return changed


def verify(s,c):
    d = s.get('defect',c['defect'])
    cid = c['component']
    part = s.get('component',cid)
    material = s.get('material',c['material'])
    order = s.get('order',material['order'])
    profile = s.get('profile',part['profile'])
    if cid not in d['components'] or material['component'] != cid or material['defect'] != d['id']:
        raise Reject('INSPECTION_SCOPE_MISMATCH',[d['id'],cid,material['id']])
    if not c['evidence']:
        raise ValueError('inspection evidence required')
    reasons = []
    if not (c['version'] == part['version'] == material['version']):
        reasons.append('COMPONENT_VERSION_MISMATCH')
    if c['actor'] == material['installer']:
        reasons.append('INSPECTOR_NOT_INDEPENDENT')
    if c['at'] <= material['at'] or order['state'] != 'awaiting' or c['at'] < order.get('candidate_at',''):
        reasons.append('INSPECTION_TOO_EARLY')
    readings = c['torque']
    if set(readings) != set(profile['points']):
        reasons.append('TORQUE_COVERAGE')
    if any(not low <= integer(readings[key]) <= high for key,(low,high) in profile['points'].items() if key in readings):
        reasons.append('TORQUE_OUT_OF_RANGE')
    previous = [i for i in s.all('inspection') if i['defect'] == d['id'] and i['component'] == cid and i['state'] in ('valid','failed')]
    if any(c['at'] < i['at'] for i in previous):
        reasons.append('STALE_INSPECTION')
    evidence = [d['id'],cid,material['id'],order['id'],profile['id'],c['evidence']]
    obj = s.new('inspection',c['id'],dict(defect=d['id'],component=cid,version=c['version'],material=material['id'],
                torque=readings,inspector=c['actor'],state='failed' if reasons else 'valid',at=c['at'], reasons=reasons,evidence=evidence))
    if 'STALE_INSPECTION' in reasons:
        return decision(reasons[0],evidence,object=obj)
    for old in previous:
        s.put('inspection',old['id'],dict(old,state='superseded',superseded_by=c['id']))
    invalidate_proofs(s,c['id'])
    changed = refresh_defects(s,c['id'])
    valid = {i['component']:i for i in s.all('inspection') if i['defect'] == d['id'] and i['state'] == 'valid'
             and s.get('component',i['component'])['version'] == i['version']}
    proof = None
    if set(valid) == set(d['components']):
        proof = s.new('proof',c['id'],dict(defect=d['id'],components={k:i['version'] for k,i in valid.items()},
                      groups=sorted(d['limits']),inspections=sorted(i['id'] for i in valid.values()),state='valid'))
        current = s.get('defect',d['id'])
        s.put('defect',d['id'],dict(current,state='released',proofs=[*current['proofs'],proof['id']]))
        changed.difference_update(d['limits'])
    sync_responsibilities(s)
    return decision(reasons[0] if reasons else 'OK',evidence,object=obj,proof=proof,
                    capacity=reconcile(s,c['id'],changed))


def revoke(s,c):
    inspection = s.expect('inspection',c['inspection'],c['revision'])
    if inspection['state'] == 'revoked' or not c['evidence'] or c['at'] < inspection['at']:
        raise Reject('REVOCATION_INVALID',[inspection['id']])
    obj = s.put('inspection',inspection['id'],dict(inspection,state='revoked',revoked_by=c['id'], revocation_evidence=c['evidence']))
    invalidate_proofs(s,c['id'])
    changed = refresh_defects(s,c['id'])
    sync_responsibilities(s)
    affected = [h['id'] for h in s.all('delivery') if c['id'] in h.get('evidence',[])]
    return decision(evidence=[inspection['id'],c['evidence'],*affected],object=obj,deliveries=affected,
                    capacity=reconcile(s,c['id'],changed))


def delivery_checks(s,c):
    device = s.get('device',c['generation'])
    proof = s.get('proof',c['proof'])
    if device['operator'] != c['actor']:
        raise Reject('OPERATOR_MISMATCH',[device['id'],device['operator']])
    config = s.get('config',c['config'])
    if device['state'] != 'accepted' or device['config'] != config['id'] or config['generation'] != device['id'] or config['state'] != 'accepted':
        raise Reject('CONFIG_NOT_ACCEPTED',[device['id'],device['config']])
    if not proof_valid(s,proof) or not groups(device).issubset(proof['groups']):
        raise Reject('PROOF_INVALID',[device['id'],proof['id'],*proof.get('inspections',[])])
    blocks = [d['id'] for d in s.all('defect') if d['hard'] and d['at'] <= s.now and d['state'] != 'released' and groups(device).intersection(d['limits'])]
    if blocks:
        raise Reject('HARD_DEFECT_OPEN',blocks)
    return device,proof


def accept(s,c):
    device,p = delivery_checks(s,c)
    key = device['id']
    obj = s.new('delivery',key,dict(generation=key,operator=c['actor'],config=c['config'],proof=p['id'],
                    original=c['id'],state='accepted',evidence=[c['config'],p['id'],c['id']]))
    return decision(evidence=obj['evidence'],object=obj)


def restore(s,c):
    device,p = delivery_checks(s,c)
    old = s.expect('delivery',device['id'],c['revision'])
    if old['state'] != 'review' or p['id'] == old['proof']:
        raise Reject('RESTORATION_NOT_PENDING',[old['id'],old['proof']])
    prior = s.get('proof',old['proof'])
    if not set(prior['components']).issubset(p['components']):
        raise Reject('REPLACEMENT_PROOF_SCOPE',[p['id'],prior['id']])
    evidence = [old['original'],old['proof'],p['id'],c['config'],c['id']]
    obj = s.put('delivery',old['id'],dict(old,state='accepted',proof=p['id'],config=c['config'],evidence=evidence))
    for r in s.all('responsibility'):
        if r['type'] == 'review' and r['generation'] == device['id'] and r['state'] == 'open':
            s.put('responsibility',r['id'],dict(r,state='closed',evidence=[*r['evidence'],*evidence]))
    return decision(evidence=evidence,object=obj)
