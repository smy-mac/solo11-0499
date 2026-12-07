import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from pathlib import Path
from threading import Barrier

from towerops.__main__ import main, dispatch, FIXTURES
from towerops.crew import position_key
from towerops.demo import Walk, encounter
from towerops.store import connect, replay


class LedgerTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(directory)
        self.db = self.directory/'tower.sqlite'
        self.input = self.directory/'command.json'
        self.w = Walk(self.call, self.object)

    def cli(self, *args, code=0):
        stream = io.StringIO()
        with redirect_stdout(stream):
            actual = main([*args,'--db',str(self.db)])
        result = json.loads(stream.getvalue())
        if code is not None:
            self.assertEqual(actual,code,result)
        else:
            self.assertEqual(actual,0 if result['ok'] else 3,result)
        return result

    def init(self,name='joint'):
        self.cli('init','--fixture',str(FIXTURES/f'{name}.json'))

    def call(self,module,action,body,code=None):
        self.input.write_text(json.dumps(body))
        return self.cli(module,action,'--input',str(self.input),code=code)

    def status(self,module='mount',*args):
        return self.cli(module,'status',*args)

    def object(self,kind,key):
        from towerops.query import KINDS
        module = next(k for k,values in KINDS.items() if kind in values)
        return next(obj for obj in self.status(module)['objects'][kind] if obj['id']==key)

    def group(self,group='main'):
        return self.status()['occupancy']['capacity'][group]

    def install_device(self, key, generation, bracket, person, operator, area, weight):
        w = self.w
        w.request(key, bracket, operator, area=area, weight=weight)
        w.reserve(key)
        job = 'job-' + key
        w.permit(job, ('high' if bracket == 'north' else 'low') + '-install', person, key)
        w.enter('enter-' + key, job, person)
        w.start('start-' + key, key, job, person, generation)
        w.receipt('fix-' + key, 'start-' + key, generation, bracket, 'fix')
        w.receipt('accepted-' + key, 'start-' + key, generation, bracket, 'accept')
        w.exit('exit-' + key, job, person)

    def replacement_ledger(self):
        self.init('batch')
        self.install_device('old-a', 'gen-old-a', 'north', 'tech-high', 'operator-a', 4, 4)
        self.install_device('old-b', 'gen-old-b', 'east', 'tech-low', 'operator-b', 4, 4)
        w = self.w
        w.request('req-a', 'north', 'operator-a', area=6, weight=6, action='replace',
                  target='gen-old-a', target_revision=w.rev('device', 'gen-old-a'))
        w.request('req-b', 'east', 'operator-b', area=2, weight=2, action='replace',
                  target='gen-old-b', target_revision=w.rev('device', 'gen-old-b'))
        return w

    def batch(self, key, pairs, reason='OK'):
        return self.w.run('mount', 'batch', key, pairs=[
            {'target': target, 'target_revision': self.w.rev('device', target),
             'request': request, 'revision': self.w.rev('request', request)}
            for target, request in pairs], reason=reason)

    def construct(self, request, generation, bracket, person, plan):
        w = self.w
        job = 'job-' + request
        w.permit(job, plan, person, request)
        w.enter('enter-' + request, job, person)
        w.start('start-' + request, request, job, person, generation)
        w.receipt('fix-' + request, 'start-' + request, generation, bracket, 'fix')
        return job

    def remove(self, key, target, bracket, operator):
        w = self.w
        w.request(key, bracket, operator, area=0, weight=0, action='remove',
                  target=target, target_revision=w.rev('device', target))

    def blocked_reserve(self, key, request, reason):
        # A rejected reserve is still a recorded command: a later genuine retry
        # of the same request must use a fresh command id, so refusals get their own.
        result = self.call('mount', 'reserve', {'id': key, 'actor': 'lead', 'at': self.w.at,
                                                'request': request,
                                                'revision': self.w.rev('request', request),
                                                'until': self.w.until})
        self.assertEqual(result['reason'], reason, result)
        return result

    def detach(self, key, target, bracket, person, plan):
        w = self.w
        job = 'job-' + key
        w.permit(job, plan, person, key)
        w.enter('enter-' + key, job, person)
        w.start('start-' + key, key, job, person, target)
        return job, w.receipt('receipt-' + key, 'start-' + key, target, bracket, 'detach')

    def test_attachment_defect_encounter_and_reopen(self):
        self.init()
        encounter(self.w)
        r = self.object('request','pending')
        self.assertEqual((r['state'],r['reserved']),('withdrawn',False))
        self.assertEqual(self.group()['actual'],[2,6])
        self.assertEqual(self.group()['limit'],[4,7])
        self.assertIn('rust',self.group()['evidence'])
        self.assertEqual(self.object('mount_permit','permit-pending')['state'],'withdrawn')
        job = self.object('job','install-pending')
        self.assertEqual(job['state'],'paused')
        self.assertIn('rust',job['evidence'])
        responsibilities = self.status('structure')['objects']['responsibility']
        self.assertEqual([(r['operator'],r['generation'],r['state']) for r in responsibilities],[('operator-a','gen-a','open')])
        self.assertIn('rust',responsibilities[0]['evidence'])
        self.assertEqual(self.object('position',position_key('independent-survey','scout'))['node'],'side')
        self.w.request('third','east')
        self.assertIn('rust',self.w.reserve('third','DEFECT_LIMIT')['evidence'])
        with closing(connect(self.db)) as db:
            seq, facts = replay(db)
            projection = {(r['kind'],r['id']):json.loads(r['body']) for r in db.execute('SELECT * FROM projection')}
            self.assertEqual(projection,{(kind,key):obj for kind, rows in facts.items() for key,obj in rows.items()})
            self.assertEqual(seq,self.status()['seq'])

    def test_double_occupancy_and_generation_safe_detach(self):
        self.init('mount')
        w = self.w
        w.run('mount','request','bad-weight',bracket='north',action='install',weight=3,reason='CABLE_SHARE_MISMATCH')
        w.install('old','gen-old','north','tech-high','operator-a')
        w.request('new',action='replace',target='gen-old',target_revision=w.rev('device','gen-old'))
        w.reserve('new')
        w.permit('replacement','high-install','tech-high','new')
        w.enter('replacement-enter','replacement','tech-high')
        w.start('replacement-start','new','replacement','tech-high','gen-new')
        w.receipt('new-fixed','replacement-start','gen-new','north','fix')
        doubled = self.group()
        self.assertEqual(doubled['actual'],[4,12])
        self.assertEqual(doubled['reserved'],[0,0])
        self.assertEqual(sum(self.group(g)['actual'][0] for g in ('main','cable')),8)
        w.receipt('new-accepted','replacement-start','gen-new','north','accept')
        self.assertEqual(self.group(),doubled)
        self.assertEqual(self.object('config','new-accepted')['previous'],'new-fixed')
        w.exit('replacement-exit','replacement','tech-high')
        w.request('detach',action='remove',target='gen-old',target_revision=w.rev('device','gen-old'),weight=0,area=0)
        w.reserve('detach')
        self.assertEqual(self.group(),doubled)
        w.permit('detach-job','high-install','tech-high','detach')
        w.enter('detach-enter','detach-job','tech-high')
        w.start('detach-start','detach','detach-job','tech-high','gen-old')
        w.receipt('wrong-detach','detach-start','gen-new','north','detach','RECEIPT_TARGET_MISMATCH')
        self.assertEqual(self.group(),doubled)
        w.receipt('actual-detach','detach-start','gen-old','north','detach')
        self.assertEqual(self.group()['actual'],[2,6])
        self.assertEqual(self.object('config','actual-detach')['mounted'],{'gen-new':'accepted'})

    def test_batch_dispatch_principle_and_pair_guards(self):
        w = self.replacement_ledger()
        self.assertEqual(self.group()['actual'], [4, 8])
        # Pair eligibility: ownership, not started, whole-sequence feasibility, exclusivity.
        self.batch('bad-mismatch', [('gen-old-a', 'req-b')], 'BATCH_PAIR_MISMATCH')
        w.request('req-x', 'north', 'operator-a', area=2, weight=2, action='replace',
                  target='gen-old-a', target_revision=w.rev('device', 'gen-old-a'))
        w.reserve('req-x')
        self.batch('bad-started', [('gen-old-a', 'req-x')], 'BATCH_PAIR_STARTED')
        w.run('mount', 'withdraw', 'drop-x', 'operator-a', request='req-x', revision=w.rev('request', 'req-x'))
        w.request('req-huge', 'north', 'operator-a', area=20, weight=20, action='replace',
                  target='gen-old-a', target_revision=w.rev('device', 'gen-old-a'))
        self.batch('bad-sequence', [('gen-old-a', 'req-huge'), ('gen-old-b', 'req-b')], 'BATCH_SEQUENCE_INFEASIBLE')
        w.run('mount', 'withdraw', 'drop-huge', 'operator-a', request='req-huge', revision=w.rev('request', 'req-huge'))
        approved = self.batch('swap', [('gen-old-a', 'req-a'), ('gen-old-b', 'req-b')])
        self.assertEqual(approved['sequence'], ['req-a', 'req-b'])
        w.request('req-a2', 'north', 'operator-a', area=2, weight=2, action='replace',
                  target='gen-old-a', target_revision=w.rev('device', 'gen-old-a'))
        self.batch('bad-twin', [('gen-old-a', 'req-a2')], 'BATCH_MEMBER_COMMITTED')
        w.run('mount', 'withdraw', 'steal-a', 'operator-a', request='req-a',
              revision=w.rev('request', 'req-a'), reason='BATCH_MEMBER_ACTIVE')
        # The dispatch principle delivers the heaviest replacement first.
        self.blocked_reserve('turn-req-b', 'req-b', 'BATCH_OUT_OF_TURN')
        w.reserve('req-a')
        job = self.construct('req-a', 'gen-new-a', 'north', 'tech-high', 'high-install')
        self.assertEqual(self.group()['actual'], [7, 14])
        # At the mid-construction peak an ordinary application no longer fits.
        w.request('ord', 'north', 'operator-c', area=2, weight=2)
        self.blocked_reserve('peak-ord', 'ord', 'CAPACITY_EXCEEDED')
        w.receipt('accept-req-a', 'start-req-a', 'gen-new-a', 'north', 'accept')
        w.exit('exit-req-a', job, 'tech-high')
        self.remove('rm-a', 'gen-old-a', 'north', 'operator-a')
        w.reserve('rm-a')
        job_rm, _ = self.detach('rm-a', 'gen-old-a', 'north', 'tech-high', 'high-install')
        self.assertEqual(self.group()['actual'], [5, 10])
        w.exit('exit-rm-a', job_rm, 'tech-high')
        # Once A's old generation is off the books the ordinary application fits again.
        w.reserve('ord')
        self.assertEqual(self.group()['reserved'], [1, 2])
        w.reserve('req-b')
        job_b = self.construct('req-b', 'gen-new-b', 'east', 'tech-low', 'low-install')
        self.assertEqual(self.group()['actual'], [6, 12])
        w.receipt('accept-req-b', 'start-req-b', 'gen-new-b', 'east', 'accept')
        w.exit('exit-req-b', job_b, 'tech-low')
        self.remove('rm-b', 'gen-old-b', 'east', 'operator-b')
        w.reserve('rm-b')
        job_rb, _ = self.detach('rm-b', 'gen-old-b', 'east', 'tech-low', 'low-install')
        w.exit('exit-rm-b', job_rb, 'tech-low')
        batch = self.object('replacement', 'swap')
        self.assertEqual(batch['state'], 'completed')
        self.assertEqual([(p['target'], p['generation'], p['stage']) for p in batch['progress']],
                         [('gen-old-a', 'gen-new-a', 'done'), ('gen-old-b', 'gen-new-b', 'done')])

    def test_batch_replans_around_ordinary_reservation(self):
        for area, weight, reason in [(2, 2, 'OK'), (3, 4, 'BATCH_SEQUENCE_BLOCKED')]:
            with self.subTest(area=area):
                self.db = self.directory / f'replan-{area}.sqlite'
                self.w = Walk(self.call, self.object)
                w = self.replacement_ledger()
                approved = self.batch('swap', [('gen-old-a', 'req-a'), ('gen-old-b', 'req-b')])
                self.assertEqual(approved['sequence'], ['req-a', 'req-b'])
                w.request('ord', 'north', 'operator-c', area=area, weight=weight)
                w.reserve('ord', reason)
                if reason == 'OK':
                    # Nothing has started, so the plan may switch: the next permit falls to B.
                    self.assertEqual(self.object('replacement', 'swap')['sequence'], ['req-b', 'req-a'])
                    w.reserve('req-a', 'CAPACITY_EXCEEDED')
                    w.reserve('req-b')
                else:
                    # It would crowd out every completion sequence; the batch itself still works.
                    self.assertEqual(self.group()['reserved'], [0, 0])
                    w.reserve('req-a')

    def test_batch_completion_under_tightened_limit(self):
        w = self.replacement_ledger()
        self.batch('swap', [('gen-old-a', 'req-a'), ('gen-old-b', 'req-b')])
        # An ordinary application before any batch permit replans the batch to B first.
        w.request('ord', 'north', 'operator-c', area=2, weight=2)
        w.reserve('ord')
        self.assertEqual(self.object('replacement', 'swap')['sequence'], ['req-b', 'req-a'])
        self.blocked_reserve('turn-req-a', 'req-a', 'CAPACITY_EXCEEDED')
        w.reserve('req-b')
        job = self.construct('req-b', 'gen-new-b', 'east', 'tech-low', 'low-install')
        self.assertEqual(self.group()['actual'], [5, 10])
        # The old generation keeps counting until the replacement is accepted.
        self.remove('rm-b', 'gen-old-b', 'east', 'operator-b')
        self.blocked_reserve('guard-rm-b', 'rm-b', 'REPLACEMENT_NOT_ACCEPTED')
        self.assertEqual(self.group()['actual'], [5, 10])
        w.receipt('accept-req-b', 'start-req-b', 'gen-new-b', 'east', 'accept')
        w.exit('exit-req-b', job, 'tech-low')
        w.reserve('rm-b')
        job_rb, detach_b = self.detach('rm-b', 'gen-old-b', 'east', 'tech-low', 'low-install')
        self.assertEqual(self.group()['actual'], [3, 6])
        w.exit('exit-rm-b', job_rb, 'tech-low')
        # Tighten the main wind limit to 12; the ordinary reservation is retained.
        w.run('structure', 'defect', 'strain', type='corrosion', components={'joint': 'joint-v0'},
              evidence='strain-gauge', limits={'main': [40, 12]})
        self.assertEqual(self.group()['limit'], [40, 12])
        self.assertEqual(self.group()['reserved'], [1, 2])
        ordinary = self.object('request', 'ord')
        self.assertEqual((ordinary['state'], ordinary['reserved']), ('held', True))
        self.blocked_reserve('limited-req-a', 'req-a', 'DEFECT_LIMIT')
        # The ledger still shows B replaced, A's old device in service, the ordinary 2 held.
        batch = self.object('replacement', 'swap')
        self.assertEqual([(p['target'], p['generation'], p['stage']) for p in batch['progress']],
                         [('gen-old-a', None, 'requested'), ('gen-old-b', 'gen-new-b', 'done')])
        self.assertEqual(self.object('device', 'gen-old-a')['state'], 'accepted')
        focused = self.status('mount', '--id', 'swap')
        self.assertEqual([(p['target'], p['generation'], p['stage'])
                          for p in focused['objects']['replacement'][0]['progress']],
                         [('gen-old-a', None, 'requested'), ('gen-old-b', 'gen-new-b', 'done')])
        self.assertEqual([b['id'] for b in self.status('mount', '--id', 'gen-old-a')['objects']['replacement']],
                         ['swap'])
        # The ordinary applicant withdraws; A continues under the tightened limit.
        w.run('mount', 'withdraw', 'drop-ord', 'operator-c', request='ord', revision=w.rev('request', 'ord'))
        self.assertEqual(self.group()['reserved'], [0, 0])
        w.reserve('req-a')
        job_a = self.construct('req-a', 'gen-new-a', 'north', 'tech-high', 'high-install')
        self.assertEqual(self.group()['actual'], [6, 12])
        w.receipt('accept-req-a', 'start-req-a', 'gen-new-a', 'north', 'accept')
        w.move('evac-req-a', job_a, 'tech-high', 'high', 'landing')
        w.exit('exit-req-a', job_a, 'tech-high')
        self.remove('rm-a', 'gen-old-a', 'north', 'operator-a')
        w.reserve('rm-a')
        job_ra, _ = self.detach('rm-a', 'gen-old-a', 'north', 'tech-high', 'high-install')
        self.assertEqual(self.group()['actual'], [4, 8])
        w.move('evac-rm-a', job_ra, 'tech-high', 'high', 'landing')
        w.exit('exit-rm-a', job_ra, 'tech-high')
        batch = self.object('replacement', 'swap')
        self.assertEqual(batch['state'], 'completed')
        self.assertEqual([p['stage'] for p in batch['progress']], ['done', 'done'])
        # Replaying B's detach receipt returns the original ruling and rewrites nothing.
        before = self.status()
        replay = self.call('mount', 'receipt', {'id': 'receipt-rm-b', 'actor': 'field', 'at': w.at,
                                                'start': 'start-rm-b', 'generation': 'gen-old-b',
                                                'bracket': 'east', 'action': 'detach',
                                                'evidence': 'field-receipt-rm-b'})
        self.assertEqual(replay, detach_b)
        self.assertEqual(self.status(), before)

    def test_late_fix_evacuation_and_midnight_handoff(self):
        self.init()
        w = self.w
        w.request('mounting')
        w.reserve('mounting')
        w.permit('high','high-install','tech-high','mounting')
        w.permit('low','low-survey','scout')
        w.enter('arrive-high','high','tech-high')
        w.enter('arrive-low','low','scout')
        w.start('opening','mounting','high','tech-high','late-gen')
        w.at = '2031-02-03T23:11:00Z'
        w.receipt('too-early','opening','late-gen','north','accept')
        w.at = '2031-02-03T23:13:00Z'
        w.receipt('pending-quality','opening','late-gen','north','accept')
        proposal = w.run('crew','handoff','handoff-old',job='high',revision=w.rev('job','high'),action='propose',incoming='relief',until=w.until)
        w.at = '2031-02-03T23:20:00Z'
        pause = w.run('crew','weather','gust',band='gust',priority=1,**{'from':w.at,'until':w.until})
        w.move('blocked','high','tech-high','high','landing','EVACUATION_AREA_OCCUPIED')
        w.move('down-low','low','scout','low','landing')
        w.move('busy','high','tech-high','high','landing','EVACUATION_AREA_OCCUPIED')
        w.exit('ground-low','low','scout')
        self.assertEqual([x['job'] for x in self.status('crew')['occupancy']['rescue']],['high'])
        w.at = '2031-02-03T23:12:00Z'
        late = w.receipt('late-fix','opening','late-gen','north','fix')
        self.assertEqual(w.receipt('late-fix','opening','late-gen','north','fix'),late)
        self.assertEqual(self.object('receipt','too-early')['reason'],'OCCURRENCE_ORDER')
        self.assertEqual(self.object('device','late-gen')['state'],'accepted')
        self.assertTrue(self.object('device','late-gen')['stop_pending'])
        self.assertEqual(self.object('config','pending-quality')['previous'],'late-fix')
        self.assertEqual(self.group()['actual'],[2,12])
        historical = self.status('crew','--as-known-seq',str(pause['seq']))
        self.assertEqual({j['state'] for j in historical['objects']['job']},{'paused'})
        self.assertEqual(historical['occupancy']['capacity']['main']['reserved'],[2,12])
        w.at = '2031-02-04T00:01:00Z'
        stale = w.run('crew','handoff','handoff-stale','relief',job='high',revision=w.rev('job','high'),action='sign',
                      proposal='handoff-old',proposal_revision=proposal['seq'],reason='HANDOFF_STALE')
        self.assertIn('device/late-gen',stale['stale'])
        self.assertEqual(self.object('job','high')['leader'],'lead')
        fresh = w.run('crew','handoff','handoff-new',job='high',revision=w.rev('job','high'),action='propose',incoming='relief',until=w.until)
        w.run('crew','handoff','handoff-sign','relief',job='high',revision=w.rev('job','high'),action='sign',proposal='handoff-new',proposal_revision=fresh['seq'])
        self.assertEqual(self.object('position',position_key('high','tech-high'))['node'],'high')
        self.assertEqual(self.object('job','high')['leader'],'relief')
        w.move('down-high','high','tech-high','high','landing')
        w.exit('ground-high','high','tech-high')
        self.assertEqual(self.status('crew')['occupancy']['rescue'],[])

    def test_revoked_proof_two_independent_restorations(self):
        self.init()
        w = self.w
        w.install('one','a','north','tech-high','operator-a',leave=False)
        w.install('two','b','east','tech-low','operator-b')
        w.defect()
        w.reinforce()
        self.assertEqual(self.object('defect','rust')['state'],'awaiting')
        w.at = '2031-02-03T23:20:00Z'
        w.inspect('first-proof')
        for gen,config in [('a','one'),('b','two')]:
            w.run('structure','accept','sign-'+gen,'operator-'+gen,generation=gen,config='accepted-'+config,proof='first-proof')
        w.run('crew','permit','recheck-work',job='job-one',revision=w.rev('job','job-one'),
              plan='high-install',request='one',mount_permit='permit-one',until=w.until)
        self.assertEqual(self.object('job','job-one')['state'],'active')
        old = w.at
        w.at = '2031-02-03T23:30:00Z'
        revocation = w.run('structure','revoke','revoke',inspection='first-proof',revision=w.rev('inspection','first-proof'),evidence='fault')
        self.assertEqual(set(revocation['deliveries']),{'a','b'})
        at_revoke = w.at
        self.assertEqual(self.object('job','job-one')['state'],'paused')
        self.assertTrue(self.group()['unload_required'])
        w.at = '2031-02-03T23:40:00Z'
        w.inspect('invalid-proof','joint-v0','COMPONENT_VERSION_MISMATCH')
        self.assertEqual(self.object('defect','rust')['state'],'restricted_again')
        w.inspect('new-proof')
        w.run('structure','restore','wrong-recipient','operator-b',generation='a',config='accepted-one',proof='new-proof',revision=w.rev('delivery','a'),reason='OPERATOR_MISMATCH')
        w.run('structure','restore','restore-a','operator-a',generation='a',config='accepted-one',proof='new-proof',revision=w.rev('delivery','a'))
        self.assertEqual(self.object('delivery','b')['state'],'review')
        w.at = '2031-02-03T23:50:00Z'
        w.run('structure','restore','restore-b','operator-b',generation='b',config='accepted-two',proof='new-proof',revision=w.rev('delivery','b'))
        for time,expected in [(old,'accepted'),(at_revoke,'review'),(w.at,'accepted')]:
            view = self.status('structure','--as-known-at',time)
            self.assertEqual({x['state'] for x in view['objects']['delivery']},{expected})
            self.assertEqual({x['original'] for x in view['objects']['delivery']},{'sign-a','sign-b'})
        self.assertEqual({r['state'] for r in self.status('structure')['objects']['responsibility']},{'closed'})
        self.assertEqual({h['original'] for h in self.status('structure','--id','first-proof')['objects']['delivery']},{'sign-a','sign-b'})

    def test_concurrent_capacity_and_id_conflict(self):
        self.init('mount')
        for key,bracket in [('x','north'),('y','east')]:
            self.w.request(key,bracket,area=4,weight=14)
        revisions = {key:self.w.rev('request',key) for key in ('x','y')}
        barrier = Barrier(2)

        def reserve(key):
            body = dict(id='reserve-'+key,actor='lead',at=self.w.at,request=key,
                        revision=revisions[key],until=self.w.until)
            with closing(connect(self.db)) as db:
                barrier.wait(timeout=5)
                return body, dispatch(db,'mount','reserve',body)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(reserve,['x','y']))
        self.assertEqual({r['reason'] for _,r in outcomes},{'OK','CAPACITY_EXCEEDED'})
        self.assertEqual(self.group()['reserved'][0],7)
        body, result = next((b,r) for b,r in outcomes if r['ok'])
        self.assertEqual(self.call('mount','reserve',body),result)
        self.assertEqual(self.call('mount','reserve',dict(body,actor='other'))['reason'],'ID_CONFLICT')

    def test_atomic_failed_defect_and_busy_retry(self):
        self.init()
        w = self.w
        w.install('base','base-gen','north','tech-high','operator-a')
        w.request('pending','east')
        w.reserve('pending')
        w.permit('pending-job','low-install','tech-low','pending')
        before = self.status('structure')
        body = dict(id='resume-me',actor='lead',at=w.at,type='connection',components={'joint':'joint-v0'},evidence='damage')
        with closing(connect(self.db)) as db:
            db.execute("CREATE TRIGGER fault BEFORE INSERT ON facts WHEN NEW.kind='job' BEGIN SELECT RAISE(ABORT,'simulated disk write failure'); END")
            self.assertEqual(self.call('structure','defect',body,4)['reason'],'DATABASE_FAILURE')
            self.assertEqual(self.status('structure'),before)
            self.assertEqual(self.object('request','pending')['state'],'reserved')
            db.execute('DROP TRIGGER fault')
            db.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.call('structure','defect',body,4)['reason'],'DATABASE_BUSY')
            db.rollback()
        self.assertTrue(self.call('structure','defect',body)['ok'])
        self.assertEqual(self.object('request','pending')['state'],'held')
        self.assertEqual(self.object('job','pending-job')['state'],'paused')

    def test_independent_crew_weather_conflict_and_correction(self):
        self.init('crew')
        w = self.w
        w.permit('low','low-survey','scout')
        w.permit('blocked','drop-survey','scout-2',reason='ISOLATION_CONFLICT')
        w.permit('no-qualification','side-survey','tech-high',reason='QUALIFICATION_REQUIRED')
        w.enter('entry','low','scout')
        w.at = '2031-02-03T23:15:00Z'
        conflict = w.run('crew','weather','conflicting',band='gust',**{'from':w.at,'until':w.until})
        self.assertEqual(self.status('crew')['occupancy']['capacity_reason'],'WEATHER_CONFLICT')
        self.assertEqual(self.object('job','low')['state'],'paused')
        fixes = w.run('crew','weather','corrected',band='calm',replaces='conflicting',replaces_revision=conflict['seq'],**{'from':w.at,'until':w.until})
        self.assertIn('conflicting',fixes['evidence'])
        self.assertEqual(self.status('crew','--as-known-seq',str(conflict['seq']))['occupancy']['capacity_reason'],'WEATHER_CONFLICT')
        self.assertEqual(self.object('job','low')['state'],'paused')
        w.run('crew','permit','recheck',job='low',revision=w.rev('job','low'),plan='low-survey',until=w.until)
        w.at = w.until
        w.run('crew','enter','end-boundary','scout',job='low',person='scout',revision=w.rev('job','low'),reason='JOB_INACTIVE')
        w.at = '2031-02-05T00:00:00Z'
        w.permit('weather-boundary','side-survey','scout-2',reason='WEATHER_MISSING')

    def test_weather_unknown_retains_physical_and_rescue_ledgers(self):
        gap_at = '2031-02-03T23:20:00Z'
        for reason in ('WEATHER_MISSING', 'WEATHER_CONFLICT'):
            with self.subTest(reason=reason):
                self.db = self.directory / (reason + '.sqlite')
                data = json.loads((FIXTURES / 'joint.json').read_text())
                if reason == 'WEATHER_MISSING':
                    data['objects']['weather']['W0']['until'] = gap_at
                fixture = self.directory / (reason + '.json')
                fixture.write_text(json.dumps(data))
                self.cli('init', '--fixture', str(fixture))
                w = Walk(self.call, self.object)
                w.install('first', 'installed-gen', 'north', 'tech-high', 'operator-a')
                w.request('pending', 'east', 'operator-b')
                w.reserve('pending')
                w.defect()
                w.permit('survey', 'side-survey', 'scout')
                w.enter('arrived', 'survey', 'scout')
                w.request('new')
                known_before = self.status()
                responsibility = self.status('structure')['objects']['responsibility']
                self.assertEqual(len(responsibility), 1)

                w.at = gap_at
                weather_evidence = {'W0'}
                replaced, replaced_revision = 'W0', 1
                if reason == 'WEATHER_CONFLICT':
                    conflict = w.run('crew', 'weather', 'conflicting', band='gust',
                                     **{'from': gap_at, 'until': w.until})
                    weather_evidence.add('conflicting')
                    replaced, replaced_revision = 'conflicting', conflict['seq']
                refused = w.reserve('new', reason)
                self.assertEqual(set(refused['evidence']), weather_evidence)
                denied_crew = w.permit('second-survey', 'low-survey', 'scout-2', reason=reason)
                self.assertEqual(set(denied_crew['evidence']), weather_evidence)
                python = sys.executable or str(Path(sys.base_prefix) / 'bin' / 'python3')
                process = subprocess.run(
                    [python, '-B', '-m', 'towerops', 'mount', 'status', '--db', str(self.db)],
                    check=False, capture_output=True, text=True,
                    cwd=Path(__file__).resolve().parent,
                )
                self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
                unknown = json.loads(process.stdout)
                occupancy = unknown['occupancy']
                self.assertEqual(unknown['seq'], denied_crew['seq'])
                self.assertEqual(occupancy['capacity_reason'], reason)
                self.assertTrue(weather_evidence | {'rust'} <= set(unknown['evidence']))
                for group, weight in [('main', 2), ('cable', 2), ('remote', 0)]:
                    row = occupancy['capacity'][group]
                    self.assertEqual(row['actual'], [weight, None])
                    self.assertEqual(row['reserved'], [weight, None])
                    self.assertIsNone(row['unload_required'])
                self.assertEqual(occupancy['capacity']['main']['limit'], [4, 7])
                self.assertEqual(unknown['objects']['device'], known_before['objects']['device'])
                self.assertEqual(self.object('request', 'pending')['state'], 'held')
                self.assertTrue(self.object('request', 'pending')['reserved'])
                self.assertFalse(self.object('request', 'new')['reserved'])
                self.assertEqual(self.status('structure')['objects']['responsibility'], responsibility)
                crew_status = self.status('crew')
                self.assertEqual(crew_status['occupancy'], occupancy)
                self.assertEqual([(j['id'], j['state']) for j in crew_status['objects']['job']],
                                 [('job-first', 'closed'), ('survey', 'paused')])
                self.assertEqual(occupancy['rescue'], known_before['occupancy']['rescue'])
                self.assertEqual(occupancy['rescue'][0]['positions'][0]['node'], 'side')

                w.at = '2031-02-03T23:25:00Z'
                corrected = w.run('crew', 'weather', 'corrected', band='calm', replaces=replaced,
                                  replaces_revision=replaced_revision, **{'from': gap_at, 'until': w.until})
                current = self.status()
                self.assertEqual(current['seq'], corrected['seq'])
                self.assertEqual(current['occupancy']['capacity_reason'], 'OK')
                self.assertIn('corrected', current['evidence'])
                self.assertEqual(current['occupancy']['capacity'], known_before['occupancy']['capacity'])
                self.assertEqual(current['occupancy']['rescue'], occupancy['rescue'])
                past = self.status('mount', '--as-known-at', gap_at)
                self.assertEqual(past, unknown)

    def test_structure_fixture_scope_and_independent_inspection(self):
        self.init('structure')
        w = self.w
        w.run('structure','accept','wrong','operator-b',generation='seed-a',config='config-seed-a',proof='baseline',reason='OPERATOR_MISMATCH')
        w.defect()
        w.run('structure','accept','hard-block','operator-a',generation='seed-a',config='config-seed-a',proof='baseline',reason='HARD_DEFECT_OPEN')
        w.reinforce()
        w.at = '2031-02-03T23:45:00Z'
        w.run('structure','verify','bad-inspector','builder',defect='rust',component='joint',version='material',material='material',
              torque={'a':7},evidence='bad-reading',reason='INSPECTOR_NOT_INDEPENDENT')
        self.assertEqual(self.object('inspection','bad-inspector')['reasons'],['INSPECTOR_NOT_INDEPENDENT','TORQUE_COVERAGE','TORQUE_OUT_OF_RANGE'])
        w.inspect('adequate')
        w.run('structure','accept','receive','operator-a',generation='seed-a',config='config-seed-a',proof='adequate')
        self.assertEqual(self.object('delivery','seed-a')['proof'],'adequate')

    def test_open_start_holds_reservation_after_withdrawal(self):
        self.init('mount')
        w = self.w
        w.request('pending')
        w.reserve('pending')
        w.permit('job','high-install','tech-high','pending')
        w.enter('enter','job','tech-high')
        w.start('start','pending','job','tech-high','unused')
        w.run('mount','withdraw','withdraw','operator-a',request='pending',revision=w.rev('request','pending'))
        self.assertEqual(self.group()['reserved'],[2,6])
        w.receipt('no-install','start','unused','north','not-installed')
        self.assertEqual(self.group()['reserved'],[0,0])
        self.assertEqual(self.status()['objects']['device'],[])

    def test_demo_is_repeatable_and_cli_errors(self):
        first = self.cli('demo')
        self.db = self.directory/'another.sqlite'
        self.assertEqual(first,self.cli('demo'))
        self.assertTrue(any(not r['ok'] for r in first['steps']))
        self.assertEqual(self.call('mount','reserve',{'id':'bad'},2)['reason'],'INPUT_ERROR')
        self.assertEqual(self.cli('mount','status','--id','missing',code=3)['reason'],'UNKNOWN_OBJECT')

    def test_missing_baseline_and_elapsed_weather_window(self):
        data = json.loads((FIXTURES/'joint.json').read_text())
        data['objects']['group']['cable']['limit'] = None
        path = self.directory/'missing.json'
        path.write_text(json.dumps(data))
        self.cli('init','--fixture',str(path))
        w = self.w
        w.request('unfunded')
        result = w.reserve('unfunded','BASELINE_MISSING')
        self.assertEqual(result['failures'],{'cable':'BASELINE_MISSING'})
        self.assertEqual(self.group()['reserved'],[0,0])
        w.permit('survey','low-survey','scout')
        w.enter('climb','survey','scout')
        w.run('crew','weather','ahead',band='gust',priority=1,
              **{'from':'2031-02-03T23:50:00Z','until':w.until})
        self.assertEqual(self.object('job','survey')['state'],'active')
        w.at = '2031-02-03T23:50:00Z'
        w.move('clock-crossing','survey','scout','low','landing','STALE_VERSION')
        w.move('descend','survey','scout','low','landing')
        self.assertEqual(self.object('job','survey')['state'],'paused')
        self.assertIn('ahead',self.object('job','survey')['evidence'])
        w.exit('exit','survey','scout')

    def test_component_coverage_requires_all_inspections(self):
        data = json.loads((FIXTURES/'structure.json').read_text())
        data['objects']['component']['second'] = dict(version='second-v0',profile='P',conservative={'main':[4,7]})
        path = self.directory/'two-components.json'
        path.write_text(json.dumps(data))
        self.cli('init','--fixture',str(path))
        w = self.w
        w.run('structure','defect','compound',type='connection',components={'joint':'joint-v0','second':'second-v0'},evidence='pair')
        w.run('structure','reinforce','work',action='open',defect='compound',components=['joint','second'])
        for key,comp in [('m-a','joint'),('m-b','second')]:
            w.run('structure','reinforce',key,'builder',action='install',defect='compound',order='work',
                  revision=w.rev('order','work'),component=comp,previous=comp+'-v0',batch='shared-batch',evidence='mat-'+key)
        for act in ('close','candidate'):
            w.run('structure','reinforce',act,action=act,defect='compound',order='work',revision=w.rev('order','work'))
        w.at = '2031-02-03T23:20:00Z'
        for key,comp,material in [('i-a','joint','m-a'),('i-b','second','m-b')]:
            result = w.run('structure','verify',key,'inspect',defect='compound',component=comp,version=material,
                           material=material,evidence='reading-'+key,torque={'a':8,'b':14})
            if key == 'i-a':
                self.assertIsNone(result['proof'])
                self.assertEqual(self.group()['limit'],[4,7])
        self.assertEqual(self.object('proof','i-b')['inspections'],['i-a','i-b'])
        self.assertEqual(self.group()['limit'],[12,24])
        w.run('structure','revoke','remove-first',inspection='i-a',revision=w.rev('inspection','i-a'),evidence='invalidate')
        self.assertEqual(self.object('proof','i-b')['state'],'invalid')
        self.assertEqual(self.group()['limit'],[4,7])
