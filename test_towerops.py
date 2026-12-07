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

    def test_coordinated_evacuation_order_guard_and_clearance(self):
        self.init('evacuation')
        w = self.w
        w.run('crew', 'permit', 'twin', plan='twin-survey', leader='lead',
              crew=['jia', 'yi'], until=w.until)
        job = self.object('job', 'twin')
        self.assertEqual(job['crew'], ['jia', 'yi'])
        w.enter('jia-up', 'twin', 'jia')
        w.enter('yi-up', 'twin', 'yi')
        w.run('crew', 'move', 'yi-to-v', 'yi', job='twin', revision=w.rev('job', 'twin'), person='yi',
              position_revision=w.rev('position', position_key('twin', 'yi')), source='U', target='V')
        self.assertEqual(self.object('position', position_key('twin', 'jia'))['node'], 'U')
        self.assertEqual(self.object('position', position_key('twin', 'yi'))['node'], 'V')
        w.run('crew', 'permit', 'solo-permit', plan='solo-survey', leader='lead', crew=['scout'], until=w.until)
        w.run('crew', 'enter', 'solo-up', 'scout', job='solo-permit', revision=w.rev('job', 'solo-permit'), person='scout')

        def issue(order_id, reason='OK'):
            return w.run('crew', 'evacuation', order_id, job='twin', revision=w.rev('job', 'twin'),
                         reason=reason)

        def evac_move(command_id, person, source, target, reason='OK'):
            return w.run('crew', 'move', command_id, person, job='twin',
                         revision=w.rev('job', 'twin'), person=person,
                         position_revision=w.rev('position', position_key('twin', person)),
                         source=source, target=target, evacuate=True, reason=reason)

        def evac_exit(command_id, person, reason='OK'):
            return w.run('crew', 'exit', command_id, person, job='twin',
                         revision=w.rev('job', 'twin'), person=person,
                         position_revision=w.rev('position', position_key('twin', person)),
                         evidence='ground-' + command_id, reason=reason)

        def replay_exit(command_id, person, position_revision):
            return w.run('crew', 'exit', command_id, person, job='twin',
                         revision=w.rev('job', 'twin'), person=person,
                         position_revision=position_revision,
                         evidence='ground-' + command_id)

        # Higher-priority gust observation suspends the job while both are on the tower.
        w.run('crew', 'weather', 'gust-wind', band='gust', priority=1,
              **{'from': w.at, 'until': w.until})
        self.assertEqual(self.object('job', 'twin')['state'], 'paused')
        self.assertEqual(self.object('job', 'solo-permit')['state'], 'paused')

        order = issue('order-1')
        self.assertEqual(order['sequence'], [
            {'person': 'jia', 'source': 'U', 'target': 'P', 'edge': 'evac-U-P'},
            {'person': 'yi', 'source': 'V', 'target': 'ground', 'edge': 'evac-V-ground'},
            {'person': 'jia', 'source': 'P', 'target': 'ground', 'edge': 'evac-P-ground'},
        ])
        self.assertEqual(self.object('job', 'twin')['evacuation'], 'order-1')
        self.assertEqual(self.object('evacuation', 'order-1')['state'], 'active')

        # Only a paused job with personnel on the tower can open a coordinated evacuation.
        w.run('crew', 'evacuation', 'wrong-leader', actor='jia', job='twin',
              revision=w.rev('job', 'twin'), reason='LEADER_REQUIRED')

        first = evac_move('jia-to-p', 'jia', 'U', 'P')
        self.assertEqual(first['order'], 'order-1')
        self.assertEqual(self.object('position', position_key('twin', 'jia'))['node'], 'P')
        # Reopening the ledger and replaying the journal keeps the reported position.
        with closing(connect(self.db)) as reopened:
            replay(reopened)
        self.assertEqual(self.object('position', position_key('twin', 'jia'))['node'], 'P')

        # P -> D is a legal single edge, but it deadlocks the two-person descent.
        dead = evac_move('jia-to-d', 'jia', 'P', 'D', 'RESCUE_WAIT_ORDER')
        self.assertIn('order-1', dead['evidence'])
        self.assertEqual(self.object('position', position_key('twin', 'jia'))['node'], 'P')
        self.assertEqual(self.object('position', position_key('twin', 'yi'))['node'], 'V')
        # Re-planning cannot authorize the dead end either. From (P, V) the
        # planner may route either crew member first, but every returned sheet
        # still reaches the ground; the P -> D report remains unorderable.
        def full(sequence):
            simulated = {'jia': 'P', 'yi': 'V'}
            for step in sequence:
                if step['source'] != simulated[step['person']]:
                    return False
                simulated[step['person']] = step['target']
            return set(simulated.values()) == {'ground'}

        replanned = issue('order-1b')
        self.assertTrue(full(replanned['sequence']))
        self.assertEqual(self.object('evacuation', 'order-1')['state'], 'superseded')
        self.assertEqual(self.object('evacuation', 'order-1b')['state'], 'active')
        self.assertEqual(evac_move('jia-to-d-again', 'jia', 'P', 'D', 'RESCUE_WAIT_ORDER')['reason'],
                         'RESCUE_WAIT_ORDER')
        self.assertEqual(self.object('position', position_key('twin', 'jia'))['node'], 'P')

        # The order witnesses a feasible sequence rather than dictating fixed steps:
        # a re-checked alternative move is accepted with a fresh remainder.
        to_q = evac_move('jia-to-q', 'jia', 'P', 'Q')
        self.assertEqual(to_q['remaining'], [
            {'person': 'jia', 'source': 'Q', 'target': 'ground', 'edge': 'evac-Q-ground'},
            {'person': 'yi', 'source': 'V', 'target': 'ground', 'edge': 'evac-V-ground'},
        ])
        # With jia still on the tower at Q, yi's old instruction cannot be reported.
        evac_exit('yi-early', 'yi', 'EVACUATION_AREA_OCCUPIED')

        # A same-priority observation with a different band makes the weather undecidable:
        # the previously planned next step is no longer acceptable even though positions match.
        conflict = w.run('crew', 'weather', 'gust-conflict', band='calm', priority=1,
                         **{'from': w.at, 'until': w.until})
        self.assertEqual(self.status('crew')['occupancy']['capacity_reason'], 'WEATHER_CONFLICT')
        stale = evac_exit('jia-waits', 'jia', 'RESCUE_WAIT_WEATHER')
        self.assertIn('order-1b', stale['evidence'])
        self.assertEqual(self.object('position', position_key('twin', 'jia'))['node'], 'Q')
        waiting = self.status('crew')
        self.assertEqual(len(waiting['occupancy']['rescue']), 2)
        occupied = {entry['job']: [p['node'] for p in entry['positions']]
                    for entry in waiting['occupancy']['rescue']}
        self.assertEqual(occupied, {'twin': ['Q', 'V'], 'solo-permit': ['S']})
        issue('order-during-conflict', 'RESCUE_WAIT_WEATHER')

        # Correcting the weather ledger resumes from actual positions, not from the stale sheet.
        w.run('crew', 'weather', 'gust-corrected', band='gust', replaces='gust-conflict',
              replaces_revision=conflict['seq'], **{'from': w.at, 'until': w.until})
        self.assertEqual(self.status('crew')['occupancy']['capacity_reason'], 'OK')
        self.assertEqual(evac_exit('jia-waits', 'jia', 'RESCUE_WAIT_WEATHER')['reason'],
                         'RESCUE_WAIT_WEATHER')
        resumed = issue('order-2')
        self.assertEqual(resumed['sequence'], [
            {'person': 'jia', 'source': 'Q', 'target': 'ground', 'edge': 'evac-Q-ground'},
            {'person': 'yi', 'source': 'V', 'target': 'ground', 'edge': 'evac-V-ground'},
        ])
        jia_pos_revision = w.rev('position', position_key('twin', 'jia'))
        jia_ground = evac_exit('jia-down', 'jia')
        self.assertEqual(jia_ground['remaining'], [
            {'person': 'yi', 'source': 'V', 'target': 'ground', 'edge': 'evac-V-ground'}])
        self.assertEqual(self.object('position', position_key('twin', 'jia'))['node'], 'ground')
        # The rescue reservation stays while one crew member remains on the tower.
        rescue = {entry['job']: entry for entry in self.status('crew')['occupancy']['rescue']}
        self.assertIn('twin', rescue)
        self.assertEqual([p['node'] for p in rescue['twin']['positions']], ['V'])
        self.assertEqual(self.object('job', 'twin')['state'], 'paused')

        # Identical re-submission of an accepted report returns the original receipt.
        self.assertEqual(replay_exit('jia-down', 'jia', jia_pos_revision), jia_ground)

        yi_ground = evac_exit('yi-down', 'yi')
        self.assertEqual(yi_ground['remaining'], [])
        self.assertEqual(self.object('evacuation', 'order-2')['state'], 'completed')
        self.assertEqual(self.object('job', 'twin')['state'], 'closed')
        final = self.status('crew')['occupancy']['rescue']
        self.assertEqual([entry['job'] for entry in final], ['solo-permit'])

        # Jobs without a coordinated evacuation keep using the single-person exit entry.
        solo = w.run('crew', 'exit', 'solo-exit', 'scout', job='solo-permit',
                     revision=w.rev('job', 'solo-permit'), person='scout',
                     position_revision=w.rev('position', position_key('solo-permit', 'scout')),
                     evidence='ground-solo')
        self.assertTrue(solo['ok'])
        self.assertNotIn('order', solo)
        self.assertEqual(self.status('crew')['occupancy']['rescue'], [])

    def test_evacuation_issuance_requires_a_complete_order(self):
        self.init('evacuation')
        w = self.w
        w.run('crew', 'permit', 'twin', plan='twin-survey', leader='lead',
              crew=['jia', 'yi'], until=w.until)
        w.enter('jia-up', 'twin', 'jia')
        w.enter('yi-up', 'twin', 'yi')
        w.run('crew', 'move', 'yi-to-v', 'yi', job='twin', revision=w.rev('job', 'twin'), person='yi',
              position_revision=w.rev('position', position_key('twin', 'yi')), source='U', target='V')
        w.run('crew', 'permit', 'solo-permit', plan='solo-survey', leader='lead', crew=['scout'], until=w.until)
        w.run('crew', 'enter', 'solo-up', 'scout', job='solo-permit',
              revision=w.rev('job', 'solo-permit'), person='scout')
        # The other job's worker moves onto Q and will not make room: Q is part of
        # yi's required clearance, so no complete descent sequence can be signed.
        w.run('crew', 'move', 'solo-to-q', 'scout', job='solo-permit',
              revision=w.rev('job', 'solo-permit'), person='scout',
              position_revision=w.rev('position', position_key('solo-permit', 'scout')),
              source='S', target='Q', evacuate=True)
        w.run('crew', 'weather', 'gust-wind', band='gust', priority=1,
              **{'from': w.at, 'until': w.until})
        refused = w.run('crew', 'evacuation', 'order-blocked', job='twin',
                        revision=w.rev('job', 'twin'), reason='RESCUE_WAIT_ORDER')
        self.assertIn('twin', refused['evidence'])
        # A walkable prefix must never be registered as an evacuable order.
        self.assertEqual(self.status('crew')['objects']['evacuation'], [])
        self.assertNotIn('evacuation', self.object('job', 'twin'))
        self.assertEqual(self.object('position', position_key('twin', 'jia'))['node'], 'U')
        self.assertEqual(self.object('position', position_key('twin', 'yi'))['node'], 'V')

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
