"""Ground tail work: residual responsibility after the last climber has exited.

When a job closes on the ground while an installation start is still waiting for
receipts (or has only reached temporary fixation), the residual obligation is
registered as *ground responsibility* bound to the original start and
generation.  It never re-occupies layers, evacuation channels or rescue slots,
and it neither restores installation permits nor grants tower access: late
field receipts keep flowing through :mod:`towerops.mount`, while the ground
holder can only hand the obligation to a confirmed successor or close it out
against an independently chosen acceptance receipt.

Handoffs bind the identity of the unsettled tail work, not the field facts
visible at proposal time.  A late fixation or an early acceptance for the same
start/generation are part of the same tail and do not invalidate a pending
proposal; the successor still has to choose and verify the signing receipt
independently at close-out.
"""
from .capacity import reconcile
from .store import Reject, decision, encode, instant, integer


def tail_key(start_id, generation):
    return encode(['ground-tail', start_id, generation])


def handoff_key(tail_id, proposal_id):
    return encode(['ground-handoff', tail_id, proposal_id])


def open_tails(s):
    return [t for t in s.all('ground_tail') if t['state'] == 'open']


def tail_for_start(s, start_id, generation=None):
    for tail in open_tails(s):
        if tail['start'] == start_id and (generation is None or tail['generation'] == generation):
            return tail
    return None


def facts(s, tail):
    """Business facts anchoring the identity of this tail work.

    A ground handoff binds the unsettled tail itself (the original start and
    generation), not the field facts visible when the proposal was made.  The
    start moving from open to fixed, a late fixation and an early acceptance are
    all events of the same tail, so they never make the proposal stale; the
    successor still chooses and verifies the signing receipt independently at
    close-out.  The snapshot therefore records only the immutable identity of
    the bound start and generation.  Facts of other tickets, jobs, starts or
    generations are never part of it, so unrelated ledger changes cannot block
    confirmation either.  Closure of the tail itself is enforced separately.
    """
    return {'start/identity': tail['start'], 'generation/identity': tail['generation']}


def register_on_exit(s, job, source=None):
    """Register ground responsibility for every unsettled installation of a closed job."""
    if job['state'] != 'closed':
        return []
    opened = []
    for start in s.all('start'):
        if start['job'] != job['id'] or start['action'] not in ('install', 'replace'):
            continue
        if start['state'] == 'open':
            pending = True
        elif start['state'] == 'fixed':
            # A fixed start only carries tail work while the device has not yet
            # passed acceptance.  An accepted generation is already complete.
            device = next((d for d in s.all('device') if d['id'] == start['generation']), None)
            pending = device is None or device['state'] != 'accepted'
        else:
            continue
        if not pending:
            continue
        key = tail_key(start['id'], start['generation'])
        if any(t['id'] == key for t in s.all('ground_tail')):
            continue
        request = s.get('request', start['request'])
        evidence = sorted(set([start['id'], job['id'], *([source] if source else [])]))
        opened.append(s.new('ground_tail', key, dict(
            start=start['id'], generation=start['generation'], request=request['id'],
            work_order=request['work_order'], bracket=start['bracket'], job=job['id'],
            holder=job['leader'], opened_by=job['leader'], opened_at=s.now,
            state='open', closeout=None, evidence=evidence)))
    return opened


def settle_on_receipt(s, start_id, generation, receipt=None):
    """Close ground responsibility once the underlying start settles itself."""
    tail = tail_for_start(s, start_id, generation)
    if tail is None:
        return
    if s.get('start', start_id)['state'] != 'settled':
        # A fixed start only settles through the dedicated ground close-out.
        return
    extra = [receipt['id']] if receipt else []
    s.put('ground_tail', tail['id'], dict(
        tail, state='closed', closeout=receipt['id'] if receipt else 'receipt',
        evidence=sorted(set([*tail['evidence'], *extra]))))
    for proposal in s.all('ground_handoff'):
        if proposal['tail'] == tail['id'] and proposal['state'] == 'proposed':
            s.put('ground_handoff', proposal['id'], dict(
                proposal, state='superseded', evidence=sorted(set([*proposal['evidence'], tail['id']]))))


def handoff(s, c):
    if c['action'] not in ('propose', 'confirm'):
        raise ValueError('invalid ground handoff action')
    if c['action'] == 'propose':
        tail = s.expect('ground_tail', c['tail'], c['tail_revision'])
        if tail['state'] != 'open':
            raise Reject('GROUND_TAIL_CLOSED', [tail['id']], object=tail)
        if c['actor'] != tail['holder']:
            raise Reject('GROUND_HOLDER_REQUIRED', [tail['id'], tail['holder']], object=tail)
        until = instant(c['until'])
        if until <= s.now:
            raise ValueError('empty handoff window')
        if c['incoming'] == tail['holder']:
            raise Reject('GROUND_INCOMING_INVALID', [tail['id'], c['incoming']])
        key = handoff_key(tail['id'], c['id'])
        obj = s.new('ground_handoff', key, dict(
            tail=tail['id'], outgoing=tail['holder'], incoming=c['incoming'],
            until=until, facts=facts(s, tail), state='proposed',
            evidence=sorted(set([tail['id'], tail['start'], tail['generation']]))))
        return decision(evidence=obj['evidence'], object=obj)
    proposal = s.expect('ground_handoff', c['proposal'], c['proposal_revision'])
    tail = s.get('ground_tail', proposal['tail'])
    if c['tail'] != tail['id'] or tail['state'] != 'open':
        raise Reject('GROUND_TAIL_CLOSED', [tail['id']], object=tail)
    if proposal['incoming'] != c['actor']:
        raise Reject('GROUND_HANDOFF_MISMATCH', [proposal['id'], tail['id']], object=tail)
    if proposal['state'] != 'proposed':
        raise Reject('GROUND_HANDOFF_NOT_OPEN', [proposal['id'], proposal['state']], object=tail)
    if tail['revision'] != integer(c['tail_revision']):
        raise Reject('STALE_VERSION', [tail['id']], revision=tail['revision'])
    if s.now >= instant(proposal['until']):
        raise Reject('GROUND_HANDOFF_WINDOW_EXPIRED', [proposal['id']], object=tail)
    # Identity binding: the proposal travels with the tail, but confirmation is
    # scoped to this tail's own business facts.  Unrelated ledger changes never
    # block it.  Facts that did not exist at proposal time (a fixation that
    # arrived afterwards) belong to the same tail and do not block either; only
    # facts the proposal actually captured changing value makes it stale.
    current = facts(s, tail)
    stale = sorted(k for k, revision in proposal['facts'].items() if current.get(k) != revision)
    if stale:
        raise Reject('GROUND_HANDOFF_STALE', [proposal['id'], tail['id'], *stale],
                     stale=stale, holder=tail['holder'], object=tail)
    updated_tail = s.put('ground_tail', tail['id'], dict(tail, holder=c['actor']))
    signed = s.put('ground_handoff', proposal['id'], dict(
        proposal, state='confirmed', confirmed_at=c['at'],
        evidence=sorted(set([*proposal['evidence'], c['id']]))))
    return decision(evidence=signed['evidence'], object=signed, tail=updated_tail)


def closeout(s, c):
    """Ground signing: the current holder applies a chosen acceptance receipt."""
    tail = s.expect('ground_tail', c['tail'], c['tail_revision'])
    if tail['state'] != 'open':
        raise Reject('GROUND_TAIL_CLOSED', [tail['id']], object=tail)
    if c['actor'] != tail['holder']:
        raise Reject('GROUND_HOLDER_REQUIRED', [tail['id'], tail['holder']], object=tail)
    receipt = s.get('receipt', c['receipt'])
    start = s.get('start', tail['start'])
    if receipt['start'] != tail['start'] or receipt['generation'] != tail['generation']:
        raise Reject('GROUND_RECEIPT_SCOPE', [receipt['id'], tail['id']], object=tail)
    if receipt['action'] != 'accept':
        raise Reject('GROUND_RECEIPT_NOT_ACCEPTANCE', [receipt['id']], object=tail)
    if receipt['state'] != 'pending':
        raise Reject('GROUND_RECEIPT_NOT_AVAILABLE', [receipt['id'], receipt['state']], object=tail)
    if start['state'] != 'fixed':
        raise Reject('GROUND_TAIL_NOT_FIXED', [tail['id'], start['state']], object=tail)
    device = s.get('device', tail['generation'])
    if device['state'] != 'fixed' or device['bracket'] != tail['bracket']:
        raise Reject('GROUND_DEVICE_NOT_FIXED', [device['id']], object=tail)
    # Original target and occurrence-order rules: acceptance must name the same
    # generation/bracket and must occur after the temporary fixation.
    if receipt['at'] < device['fixed_at']:
        raise Reject('OCCURRENCE_ORDER', [receipt['id'], device['id']], object=tail)
    from .mount import apply_acceptance
    reason = apply_acceptance(s, receipt, device)
    if reason != 'OK':
        return decision(reason, [receipt['id'], tail['id']],
                        object=s.get('receipt', receipt['id']), tail=tail)
    updated_tail = s.put('ground_tail', tail['id'], dict(
        tail, state='closed', closeout=receipt['id'],
        evidence=sorted(set([*tail['evidence'], receipt['id']]))))
    for proposal in s.all('ground_handoff'):
        if proposal['tail'] == tail['id'] and proposal['state'] == 'proposed':
            s.put('ground_handoff', proposal['id'], dict(
                proposal, state='superseded', evidence=sorted(set([*proposal['evidence'], receipt['id']]))))
    from .structure import sync_responsibilities
    sync_responsibilities(s)
    return decision(evidence=updated_tail['evidence'], object=updated_tail,
                    receipt=s.get('receipt', receipt['id']), device=s.get('device', device['id']),
                    capacity=reconcile(s, receipt['id']))
