"""Queries over a consistent prefix of the journal."""
import json

from .capacity import exceed, load
from .crew import positions, retained
from .store import Reject, decision, replay, instant

KINDS = {
    'mount': ('segment','bracket','group','request','mount_permit','start','receipt','device','config',
              'ground_tail','ground_handoff'),
    'crew': ('plan','job','crew_permit','position','handoff','rescue','weather','qualification','node','edge','band',
             'ground_tail','ground_handoff'),
    'ground': ('ground_tail','ground_handoff','start','receipt','device','config','request','job'),
    'structure': ('component','defect','order','batch','material','inspection','proof','delivery','responsibility','device'),
}


class Historical:
    def __init__(self, entities, now):
        self.entities, self.now = entities, now

    def all(self, kind):
        return list(self.entities.get(kind, {}).values())

    def get(self, kind, key):
        try:
            return self.entities[kind][key]
        except KeyError:
            raise Reject('UNKNOWN_OBJECT',[key],kind=kind) from None


def status(db, module, key=None, cutoff=None, sequence=None):
    db.execute('BEGIN')
    try:
        seq, entities = replay(db, cutoff, sequence)
        if not seq:
            return decision('NO_KNOWN_STATE',seq=0,objects={},occupancy=None)
        at = db.execute('SELECT accepted FROM commands WHERE seq=?',(seq,)).fetchone()[0]
        s = Historical(entities, instant(cutoff) if cutoff else at)
        objects = {kind:s.all(kind) for kind in KINDS[module]}
        refs = {key} if key else set()
        matches = []
        if key:
            # Ground tail work is keyed by an encoded id; seed the bound start,
            # generation and their business references directly so the graph walk
            # stays inside this tail instead of leaking through shared groups.
            ground_seeds = [entities.get('ground_tail', {}).get(key),
                            entities.get('ground_handoff', {}).get(key)]
            handoff = ground_seeds[1]
            if handoff is not None and handoff.get('tail'):
                ground_seeds[0] = entities.get('ground_tail', {}).get(handoff['tail'])
            for seed in ground_seeds:
                if seed is None:
                    continue
                refs.update(x for x in (seed.get('start'), seed.get('generation'),
                                        seed.get('job'), seed.get('request'),
                                        seed.get('bracket'), seed.get('tail')) if isinstance(x, str))
            # Follow business references, including original delivery and inspection descendants.
            fields = ('request','mount_permit','job','start','generation','bracket','segment','group','defect',
                      'order','component','proof','original','delivery','restriction_evidence','previous','invalidated_by','revoked_by',
                      'material','batch','operator','config','inspections','evidence','proofs','superseded_by','target','person',
                      'tail','holder','closeout','work_order','proposal')
            while True:
                additions = set()
                for kind, rows in objects.items():
                    for obj in rows:
                        links = {obj['id']}
                        for field in fields:
                            value = obj.get(field)
                            if isinstance(value,str): links.add(value)
                            if isinstance(value,list): links.update(x for x in value if isinstance(x,str))
                        if links.intersection(refs) and (kind,obj) not in matches:
                            matches.append((kind,obj))
                            additions.add(obj['id'])
                if additions <= refs:
                    break
                refs.update(additions)
            objects = {kind:[obj for k,obj in matches if k == kind] for kind in objects}
        capacity = None
        evidence = set()
        try:
            capacity, ids = load(s,s.now)
            evidence.update(ids)
            for row in capacity.values():
                row['unload_required'] = exceed(row,False)
                evidence.update(row['evidence'])
            capacity_reason = 'OK'
        except Reject as exc:
            capacity_reason = exc.result['reason']
            evidence.update(exc.result['evidence'])
            capacity, _ = load(s,s.now,unknown_wind=True)
            for row in capacity.values():
                overweight = row['limit'] is not None and row['actual'][0] > row['limit'][0]
                row['unload_required'] = True if overweight else None
                evidence.update(row['evidence'])
        journal = []
        for row in db.execute('SELECT * FROM commands WHERE seq<=? ORDER BY seq',(seq,)):
            result = json.loads(row['result'])
            if ((not key and row['route'].startswith(module + ' ')) or
                (key and (row['id'] in refs or refs.intersection(result['evidence'])))):
                journal.append(dict(route=row['route'], request=json.loads(row['request']), result=result))
                evidence.update(result['evidence'])
        rescue = [{'job':j['id'],'rescue':j['rescue'],'layer':j['layer'],'impact':j['impact'],
                   'positions':positions(s,j)} for j in s.all('job') if retained(s,j,s.now)]
        return decision('OK' if not key or matches or journal else 'UNKNOWN_OBJECT',evidence,seq=seq,accepted=at,
                        objects=objects,occupancy={'capacity':capacity,'capacity_reason':capacity_reason,'rescue':rescue},
                        decisions=journal)
    finally:
        db.rollback()
