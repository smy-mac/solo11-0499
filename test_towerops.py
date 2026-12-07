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


class GroundTailTests(unittest.TestCase):
    """Ground tail work registered when the last climber exits with unfinished installs."""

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

    def status(self,module='ground',*args):
        return self.cli(module,'status',*args)

    def object(self,kind,key):
        from towerops.query import KINDS
        module = next(k for k,values in KINDS.items() if kind in values)
        return next(obj for obj in self.status(module)['objects'][kind] if obj['id']==key)

    def tails(self):
        return self.status()['objects']['ground_tail']

    def configs(self):
        return self.status('mount')['objects']['config']

    def devices(self):
        return self.status('mount')['objects']['device']

    def test_last_exit_opens_ground_tail_and_frees_rescue_slot(self):
        self.init()
        w = self.w
        start, tail_id = w.open_ground_tail('mounting','late-gen')
        tail = self.object('ground_tail', tail_id)
        self.assertEqual(tail['state'],'open')
        self.assertEqual(tail['holder'],'lead')
        self.assertEqual((tail['start'],tail['generation']),(start,'late-gen'))
        self.assertEqual(tail['work_order'],'ticket-mounting')
        # The job is closed and no longer occupies any layer, channel or rescue slot.
        self.assertEqual(self.object('job','job-mounting')['state'],'closed')
        self.assertEqual(self.status('crew')['occupancy']['rescue'],[])
        # A second ticket that meets the remaining conditions takes the freed rescue slot.
        w.tick()
        w.request('next','east',operator='operator-b')
        w.reserve('next')
        w.permit('job-next','low-install','tech-low','next')
        rescue = self.status('crew')['occupancy']['rescue']
        self.assertEqual([row['job'] for row in rescue],['job-next'])
        # The ground tail grants no climbing access and cannot revive the closed job.
        w.run('crew','enter','no-climb',actor='tech-high',job='job-mounting',
              revision=w.rev('job','job-mounting'),person='tech-high',reason='JOB_INACTIVE')
        w.run('crew','handoff','no-field-handoff',job='job-mounting',
              revision=w.rev('job','job-mounting'),action='propose',incoming='relief',
              until=w.until,reason='NO_RETAINED_JOB')

    def test_late_fix_posts_actual_load_and_keeps_early_accept_pending(self):
        self.init()
        w = self.w
        start, tail_id = w.open_ground_tail('mounting','late-gen')
        self.assertEqual(self.group_reserved(),[2,6])
        # Acceptance arrives first; it is stored as a fact with its real occurrence time.
        w.run('mount','receipt','acc-early',actor='field',at='2031-02-03T23:22:00Z',
              start=start,generation='late-gen',bracket='north',action='accept',evidence='acc-ev')
        self.assertEqual(self.object('receipt','acc-early')['state'],'pending')
        # The fixation arrives later but occurred earlier; permit is already settled.
        w.run('mount','receipt','late-fix',actor='field',at='2031-02-03T23:21:00Z',
              start=start,generation='late-gen',bracket='north',action='fix',evidence='fix-ev')
        device = self.object('device','late-gen')
        self.assertEqual(device['state'],'fixed')
        self.assertTrue(device['stop_pending'])
        self.assertEqual([c['id'] for c in self.configs()],['late-fix'])
        # The reservation is converted into actual load, not counted twice.
        self.assertEqual(self.group_reserved(),[0,0])
        self.assertEqual(self.status('mount')['occupancy']['capacity']['main']['actual'],[2,6])
        # The early acceptance remains pending signing material and produced no config.
        self.assertEqual(self.object('receipt','acc-early')['state'],'pending')
        self.assertEqual(self.object('start',start)['state'],'fixed')
        # The tail is still the single open responsibility for this start.
        self.assertEqual(len(self.tails()),1)
        self.assertEqual(self.tails()[0]['id'],tail_id)

    def group_reserved(self):
        return self.status('mount')['occupancy']['capacity']['main']['reserved']

    def test_only_current_holder_signs_and_closeout_is_idempotent(self):
        self.init()
        w = self.w
        start, tail_id = w.open_ground_tail('mounting','late-gen')
        w.run('mount','receipt','acc',actor='field',at='2031-02-03T23:22:00Z',
              start=start,generation='late-gen',bracket='north',action='accept',evidence='acc-ev')
        w.run('mount','receipt','fix',actor='field',at='2031-02-03T23:21:00Z',
              start=start,generation='late-gen',bracket='north',action='fix',evidence='fix-ev')
        tail = self.object('ground_tail',tail_id)
        # A non-holder cannot propose; the outgoing holder cannot sign once replaced.
        w.ground_propose('gh-bad',tail_id,tail['revision'],actor='intruder',reason='GROUND_HOLDER_REQUIRED')
        proposal = w.ground_propose('gh-one',tail_id,tail['revision'])
        w.ground_confirm('gh-two',tail_id,w.rev('ground_tail',tail_id),
                         proposal['object']['id'],proposal['seq'])
        self.assertEqual(self.object('ground_tail',tail_id)['holder'],'relief')
        # The previous holder attempting close-out changes nothing.
        w.ground_close('gc-refused',tail_id,w.rev('ground_tail',tail_id),'acc',
                       actor='lead',reason='GROUND_HOLDER_REQUIRED')
        self.assertEqual(self.object('device','late-gen')['state'],'fixed')
        self.assertEqual([c['id'] for c in self.configs()],['fix'])
        # The current holder signs against the chosen acceptance receipt.
        signed = w.ground_close('gc-ok',tail_id,w.rev('ground_tail',tail_id),'acc',actor='relief')
        self.assertTrue(signed['ok'])
        self.assertEqual(self.object('device','late-gen')['state'],'accepted')
        self.assertEqual([c['id'] for c in self.configs()],['fix','acc'])
        self.assertEqual(self.object('ground_tail',tail_id)['state'],'closed')
        self.assertEqual(self.object('ground_tail',tail_id)['closeout'],'acc')
        # Actual load is still a single record, never duplicated.
        self.assertEqual(self.status('mount')['occupancy']['capacity']['main']['actual'],[2,6])
        # Replaying the exact successful command returns the stored result.
        journal = self.status('ground','--id',tail_id)['decisions']
        original = next(d['request'] for d in journal if d['route'] == 'ground closeout'
                        and d['request']['id'] == 'gc-ok')
        self.assertEqual(self.call('ground','closeout',dict(original)),signed)
        # A fresh command id cannot reclaim responsibility or make a second accepted config.
        w.ground_close('gc-again',tail_id,signed['object']['revision'],'acc',
                       actor='relief',reason='GROUND_TAIL_CLOSED')
        self.assertEqual([c['id'] for c in self.configs()],['fix','acc'])

    def test_handoff_binds_tail_identity_across_late_field_facts(self):
        self.init()
        w = self.w
        start, tail_id = w.open_ground_tail('mounting','late-gen')
        # A proposes while the start is still open and no fixation has arrived.
        proposal = w.ground_propose('gh-one',tail_id,w.rev('ground_tail',tail_id))
        # An acceptance (occurring after the unseen fixation) arrives, then the fixation.
        w.run('mount','receipt','acc',actor='field',at='2031-02-03T23:22:00Z',
              start=start,generation='late-gen',bracket='north',action='accept',evidence='acc-ev')
        w.run('mount','receipt','fix',actor='field',at='2031-02-03T23:21:00Z',
              start=start,generation='late-gen',bracket='north',action='fix',evidence='fix-ev')
        # B confirms the original proposal: the same tail work, not the stale field facts.
        confirm_rev = w.rev('ground_tail',tail_id)
        confirmed = w.ground_confirm('gh-two',tail_id,confirm_rev,
                                     proposal['object']['id'],proposal['seq'])
        self.assertTrue(confirmed['ok'])
        self.assertEqual(self.object('ground_tail',tail_id)['holder'],'relief')
        self.assertEqual(confirmed['object']['state'],'confirmed')
        # A new command id cannot confirm the already-accepted proposal again:
        # the proposal object itself has moved on, so optimistic concurrency rejects it.
        w.ground_confirm('gh-three',tail_id,confirm_rev,
                         proposal['object']['id'],proposal['seq'],reason='STALE_VERSION')
        # Referencing the confirmed proposal by its current revision still reports it as closed.
        w.ground_confirm('gh-four',tail_id,confirm_rev,
                         proposal['object']['id'],w.rev('ground_handoff',proposal['object']['id']),
                         reason='GROUND_HANDOFF_NOT_OPEN')
        # The query shows who can currently sign and which work the handoff carried.
        view = self.status('ground','--id',tail_id)
        stored = next(h for h in view['objects']['ground_handoff'])
        self.assertEqual(stored['facts'],{'start/identity':start,'generation/identity':'late-gen'})
        self.assertEqual(stored['incoming'],'relief')
        # B still must independently choose and verify the signing receipt.
        w.ground_close('gc-ok',tail_id,w.rev('ground_tail',tail_id),'acc',actor='relief')
        self.assertEqual(self.object('device','late-gen')['state'],'accepted')

    def test_not_installed_releases_reservation_and_closes_tail(self):
        self.init()
        w = self.w
        start, tail_id = w.open_ground_tail('mounting','late-gen')
        proposal = w.ground_propose('gh-one',tail_id,w.rev('ground_tail',tail_id))
        w.run('mount','receipt','unused',actor='field',at='2031-02-03T23:30:00Z',
              start=start,generation='late-gen',bracket='north',
              action='not-installed',evidence='unused-ev')
        # Original reservation write-off behavior, and the ground duty ends together.
        self.assertEqual(self.group_reserved(),[0,0])
        self.assertEqual(self.devices(),[])
        self.assertEqual(self.object('ground_tail',tail_id)['state'],'closed')
        self.assertEqual(self.object('ground_tail',tail_id)['closeout'],'unused')
        self.assertEqual(self.object('ground_handoff',proposal['object']['id'])['state'],'superseded')
        # The old proposal cannot re-hang work that has already been settled.
        w.ground_confirm('gh-two',tail_id,w.rev('ground_tail',tail_id),
                         proposal['object']['id'],proposal['seq'],reason='STALE_VERSION')

    def test_closeout_rejects_wrong_generation_and_early_acceptance(self):
        self.init()
        w = self.w
        start, tail_id = w.open_ground_tail('mounting','late-gen')
        w.run('mount','receipt','fix',actor='field',at='2031-02-03T23:21:00Z',
              start=start,generation='late-gen',bracket='north',action='fix',evidence='fix-ev')
        # A foreign generation is isolated at intake and cannot be signing material.
        w.run('mount','receipt','wrong-gen',actor='field',at='2031-02-03T23:23:00Z',
              start=start,generation='other-gen',bracket='north',
              action='accept',evidence='wrong-ev',reason='RECEIPT_TARGET_MISMATCH')
        self.assertEqual(self.object('receipt','wrong-gen')['reason'],'RECEIPT_TARGET_MISMATCH')
        w.ground_close('gc-wrong',tail_id,w.rev('ground_tail',tail_id),'wrong-gen',
                       actor='lead',reason='GROUND_RECEIPT_SCOPE')
        # An acceptance that occurred before the fixation is isolated by occurrence order.
        w.run('mount','receipt','early',actor='field',at='2031-02-03T23:05:00Z',
              start=start,generation='late-gen',bracket='north',action='accept',
              evidence='early-ev',reason='OCCURRENCE_ORDER')
        self.assertEqual(self.object('receipt','early')['state'],'isolated')
        w.ground_close('gc-early',tail_id,w.rev('ground_tail',tail_id),'early',
                       actor='lead',reason='GROUND_RECEIPT_NOT_AVAILABLE')
        # Nothing advanced: the device stays fixed and no acceptance config exists.
        self.assertEqual(self.object('device','late-gen')['state'],'fixed')
        self.assertEqual([c['id'] for c in self.configs()],['fix'])
        self.assertEqual(self.object('ground_tail',tail_id)['state'],'open')

    def test_survey_and_fully_accepted_install_open_no_tail(self):
        self.init()
        w = self.w
        # A survey job has no installation start, so exiting opens no ground tail.
        w.permit('survey','low-survey','scout')
        w.enter('survey-entry','survey','scout')
        w.move('survey-down','survey','scout','low','landing')
        w.exit('survey-exit','survey','scout')
        self.assertEqual(self.tails(),[])
        # An installation accepted before the last exit has no pending tail work.
        w.install('done','gen-done','north','tech-high','operator-a')
        self.assertEqual(self.tails(),[])
        self.assertEqual(self.object('device','gen-done')['state'],'accepted')

    def test_receipts_without_ground_tail_keep_original_behavior(self):
        self.init()
        w = self.w
        # Fix then accept while the crew is still on the tower: no tail, auto acceptance.
        w.request('quick')
        w.reserve('quick')
        w.permit('job-quick','high-install','tech-high','quick')
        w.enter('quick-enter','job-quick','tech-high')
        w.start('quick-start','quick','job-quick','tech-high','gen-quick')
        w.receipt('quick-fix','quick-start','gen-quick','north','fix')
        w.receipt('quick-acc','quick-start','gen-quick','north','accept')
        self.assertEqual(self.tails(),[])
        self.assertEqual(self.object('device','gen-quick')['state'],'accepted')
        self.assertEqual(self.object('receipt','quick-acc')['state'],'applied')
        self.assertEqual([c['id'] for c in self.configs()],['quick-fix','quick-acc'])
        # An open start closed by not-installed keeps the original reservation write-off.
        w.tick()
        w.request('unused','east')
        w.reserve('unused')
        w.permit('job-unused','low-install','tech-low','unused')
        w.enter('unused-enter','job-unused','tech-low')
        w.start('unused-start','unused','job-unused','tech-low','gen-unused')
        w.move('unused-move','job-unused','tech-low','low','landing')
        reserved = self.status('mount')['occupancy']['capacity']['main']['reserved']
        self.assertEqual(reserved[0],2)
        self.assertGreater(reserved[1],0)
        w.receipt('unused-ni','unused-start','gen-unused','east','not-installed')
        self.assertEqual(self.tails(),[])
        self.assertEqual(self.status('mount')['occupancy']['capacity']['main']['reserved'],[0,0])
