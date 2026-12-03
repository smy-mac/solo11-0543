import json
import sqlite3
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from wind_turbine import audit, drive, joint, rotor, store, yaw
from wind_turbine.__main__ import main
from wind_turbine.demo import FIXTURES, joint_case, obs

ROOT = Path(__file__).resolve().parents[1]


class Baseline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for module in (rotor,yaw,drive,joint,store,audit):
            print(module.__file__)
            assert Path(module.__file__).resolve().parent == ROOT/'wind_turbine'

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)/'test.db'
        self.assertEqual(self.cli('init'), {'code':'OK','schema':1})

    def cli(self, *args, status=0):
        with redirect_stdout(StringIO()) as output:
            code = main(['--db',str(self.path),*args])
        self.assertEqual(code,status,output.getvalue())
        return json.loads(output.getvalue())

    def write(self, scene, action, data, status=0, interrupt=False):
        path = self.path.with_name('input.json')
        path.write_text(json.dumps(data))
        return self.cli('joint',action,'--scene',scene,'--input',str(path),
                        *(['--test-interrupt'] if interrupt else []),status=status)

    def opening(self, scene='scene', **initial):
        return self.write(scene,'create',dict(event_id='create',version=0,
                          initial=dict(history={'-1':obs(),'0':obs()},**initial)))

    def case(self, kind, failed, interrupt_at_start=False):
        name = f'{kind}-{failed}'
        def public(_, scene, action, data):
            if interrupt_at_start and action=='step' and data['beat']==1:
                self.assertEqual(self.write(scene,action,data,status=4,interrupt=True)['code'],'STORAGE_OR_AUDIT_ERROR')
                with store.Store(self.path) as reopened:
                    self.assertEqual(reopened.scene(scene)['version'],data['version'])
                    self.assertEqual(reopened.scene(scene)['beat'],0)
                    for table in (*store.FRAMES,'incidents'):
                        self.assertEqual(reopened.db.execute(f'SELECT COUNT(*) FROM {table} WHERE scene=?',(scene,)).fetchone()[0],0)
                    self.assertNotIn('revision',reopened.observation(scene,1))
                    self.assertIsNone(reopened.db.execute('SELECT 1 FROM receipts WHERE scene=? AND event=?',(scene,data['event_id'])).fetchone())
            return self.write(scene,action,data,status=2 if data['event_id']=='stale-repair' else 0)
        rows = joint_case(None,name,kind,failed,public)
        steps = {r['beat']:r for r in rows if 'frames' in r}
        snapshot = self.cli('joint','show','--scene',name)
        self.assertEqual(snapshot['version'],rows[-1]['version'])
        self.assertEqual(snapshot['state'],rows[-1]['state'])
        if failed:
            self.assertEqual(snapshot['incidents'][0]['generation'],1)
            self.assertEqual(snapshot['incidents'][0]['closed'],6)
            self.assertEqual(steps[5]['state']['mode'],'LIMITED')
            self.assertEqual(steps[5]['frames']['drive']['energy'],'0')
            self.assertEqual(steps[6]['state']['mode'],'RUN')
            self.assertEqual(steps[6]['frames']['drive']['energy'],'2/3')
        self.assertEqual(self.cli('audit')['code'],'OK')
        return steps,snapshot

    def test_pitch_jam_stale_repair_and_restart(self):
        good,_ = self.case('pitch',False)
        r = good[1]['frames']
        self.assertEqual((r['rotor']['aero'],r['drive']['pressure'],r['drive']['torque'],r['drive']['speed'],r['drive']['energy']),('16','4','8','3','24'))
        bad,snapshot = self.case('pitch',True)
        self.assertEqual([bad[n]['state']['count'] for n in range(2,6)],[0,0,1,2])
        self.assertEqual(bad[4]['code'],'RESTART_NOT_READY')
        self.assertEqual([tuple(b['pitch'] for b in bad[n]['frames']['rotor']['blades']) for n in range(1,7)],
                         [('10','10','0'),('20','20','10'),('30','30','20'),('30','30','30'),('30','30','30'),('20','20','20')])
        first = bad[1]['frames']
        self.assertEqual((first['rotor']['aero'],first['rotor']['spread'],first['drive']['speed'],first['drive']['torque']),('56/3','10','0','0'))
        self.assertEqual((first['drive']['oil']['temperature'],first['drive']['bearing']['temperature']),('38','40'))
        self.assertEqual(snapshot['incidents'][0]['reasons'],['PITCH_JAM','PITCH_SPREAD'])
        self.assertEqual(snapshot['current']['blade_states']['blade3']['status'],'READY')
        self.assertEqual(bad[6]['frames']['rotor']['aero'],'16/3')

    def test_cable_limit_unwind_and_idempotence(self):
        good,_ = self.case('yaw',False)
        self.assertEqual((good[1]['frames']['yaw']['cable']['twist'],good[1]['frames']['drive']['energy']),('30','24'))
        bad,snapshot = self.case('yaw',True)
        self.assertEqual(snapshot['incidents'][0]['reasons'],['CABLE_LOCK'])
        frames = bad[1]['frames']
        self.assertEqual((frames['yaw']['candidate_twist'],frames['yaw']['error'],frames['rotor']['aero'],frames['drive']['energy']),('35','10','40/3','0'))
        for beat, heading, twist in [(1,'0','25'),(2,'350','15'),(3,'0','25')]:
            y = bad[beat]['frames']['yaw']
            self.assertEqual((y['position']['heading'],y['cable']['twist']),(heading,twist))
        self.assertTrue(bad[2]['frames']['yaw']['unwinding'])
        old = self.write('yaw-True','step',dict(event_id='beat-2',version=1,beat=2,observation=obs(),unwind=True))
        self.assertEqual(old,bad[2])
        self.assertEqual(self.cli('joint','show','--scene','yaw-True'),snapshot)
        historical = self.cli('yaw','show','--scene','yaw-True','--beat','1')['frames']['yaw'][0]
        self.assertTrue(historical['blocked'])

    def test_pump_rollback_reopen_and_limited_energy(self):
        good,_ = self.case('pump',False)
        d = good[1]['frames']['drive']
        self.assertEqual((d['viscosity'],d['pressure'],d['cooling'],d['energy']),('2','4','2','24'))
        bad,_ = self.case('pump',True,True)
        self.assertEqual(bad[1]['frames']['drive']['pressure_cause'],'PUMP_FAILED')
        self.assertEqual([(r['frames']['drive']['oil']['temperature'],r['frames']['drive']['bearing']['temperature']) for r in bad.values()],
                         [('40','44'),('38','42'),('36','40'),('34','38'),('32','36'),('31','35')])
        self.assertEqual([bad[n]['state']['count'] for n in range(1,6)],[0,0,0,1,2])
        self.assertEqual(bad[6]['frames']['drive']['torque'],'4')

    def test_independent_fixtures_and_exact_boundaries(self):
        for family in ('rotor','yaw','drive'):
            for style in ('normal','failure'):
                name = f'{family}-{style}'
                self.cli(family,'run','--fixture',str(FIXTURES/(name+'.json')))
                data = self.cli(family,'show','--scene',name,'--beat','1')
                self.assertEqual(data['frames'][family][0]['source'],family)
        rotor_frames = self.cli('rotor','show','--scene','rotor-failure')['frames']['rotor']
        self.assertIn('GUST',rotor_frames[1]['reasons'])
        self.assertEqual(rotor_frames[1]['window']['peak'],'14')
        self.assertIsNone(rotor_frames[2]['window']['mean'])
        snapshot = self.cli('drive','show','--scene','drive-failure')['frames']['drive']
        self.assertEqual(snapshot[0]['candidate_torque'],'4')
        self.assertEqual(snapshot[0]['bearing']['temperature'],'50')
        self.assertEqual(snapshot[0]['reasons'],['HOT'])
        self.assertEqual(snapshot[1]['pressure'],'0')
        for name, oil, bearing in [('threshold',50,40),('warm',40,59),('viscosity','51',40)]:
            initial = dict(oil=oil,bearing=bearing)
            fixture = dict(scene=name,create=dict(event_id='open',version=0,initial=initial),
                           events=[dict(action='step',input=dict(event_id='step',version=0,beat=1,aero=16,speed=2))])
            p = self.path.with_name('fixture.json'); p.write_text(json.dumps(fixture))
            d = self.cli('drive','run','--fixture',str(p))['results'][-1]['frames']['drive']
            if name == 'threshold':
                self.assertEqual((d['viscosity'],d['pressure'],d['reasons']),('3/2','3',[]))
            elif name == 'warm':
                self.assertEqual((d['candidate_torque'],d['candidate_temperatures'][1],d['reasons']),('21/5','1011/20',[]))
            else:
                self.assertEqual(d['pressure_cause'],'LOW_VISCOSITY')
        self.opening(pitches=[0,0,18])
        r = self.write('scene','step',dict(event_id='spread',version=0,beat=1,observation=obs()))
        self.assertEqual(r['frames']['rotor']['spread'],'8')
        self.assertNotIn('PITCH_SPREAD',r['reasons'])
        self.assertEqual(yaw.wrap(180),-180)

    def test_observation_revisions_missing_and_event_identity(self):
        self.opening()
        send = lambda action, **data: self.write('scene',action,data)
        send('observe',event_id='missing',version=0,beat=1,observation={'missing':True})
        good = send('observe',event_id='good',version=1,beat=1,observation=obs('8.0'))
        stale = self.write('scene','step',dict(event_id='stale-ref',version=2,beat=1,observation_ref='missing'),status=2)
        self.assertEqual(stale['code'],'OBSERVATION_REFERENCE_MISMATCH')
        self.assertEqual(send('observe',event_id='good',version=1,beat=1,observation=obs('16/2')),good)
        r = send('step',event_id='settle',version=2,beat=1,observation_ref='good')
        entries = r['frames']['rotor']['window']['observations']
        self.assertEqual([(o['beat'],o['revision'],o['source']) for o in entries],[(-1,1,'joint'),(0,1,'joint'),(1,2,'joint')])
        self.assertEqual(self.write('scene','observe',dict(event_id='late',version=3,beat=1,observation=obs()),status=2)['code'],'BEAT_CONFLICT')
        self.assertEqual(self.write('scene','observe',dict(event_id='good',version=1,beat=1,observation=obs(9)),status=2)['code'],'EVENT_CONFLICT')
        gap = send('step',event_id='gap',version=3,beat=2)
        self.assertEqual((gap['state']['mode'],gap['frames']['yaw']['actual'],gap['frames']['rotor']['aero']),('BRAKED','0','0'))
        self.assertEqual(gap['frames']['rotor']['window']['gaps'],[dict(beat=2,reason='ABSENT')])
        self.assertEqual(self.cli('audit')['code'],'OK')

    def test_continued_unwind_and_limited_relapse(self):
        self.opening(mode='BRAKED',locked=True,twist=30,pitches=[30,30,30],heading=20)
        def send(n, **data):
            return self.write('scene','step',dict(event_id=f'step-{n}',version=n-1,beat=n,**data))
        one = send(1,unwind=True)
        self.assertEqual(one['frames']['yaw']['cable'],dict(locked=True,mode='UNWIND',twist='20'))
        two = send(2,observation=obs())
        self.assertEqual(two['frames']['yaw']['cable'],dict(locked=False,mode='ALIGN',twist='10'))
        self.assertTrue(two['frames']['yaw']['unwinding'])
        for beat in (3,4):
            self.assertEqual(send(beat,observation=obs())['state']['count'],0 if beat==3 else 1)
        self.assertEqual(send(5,observation=obs(),restart=True,incident=1)['state']['mode'],'LIMITED')
        relapse = send(6,observation=obs(14))
        self.assertEqual((relapse['state']['mode'],relapse['state']['generation'],relapse['state']['count']),('BRAKED',1,0))
        self.assertEqual(relapse['reasons'],['GUST'])
        self.assertEqual(self.cli('joint','show','--scene','scene')['incidents'][0]['episodes'][-1]['old_mode'],'LIMITED')

    def test_concurrent_version_conflict_and_audit_tamper(self):
        self.opening()
        barrier = Barrier(2)
        def competitor(event):
            with store.Store(self.path) as connection:
                barrier.wait(timeout=5)
                return joint.submit(connection,'scene','step',dict(event_id=event,version=0,beat=1,observation=obs()))
        with ThreadPoolExecutor(2) as pool:
            rows = list(pool.map(competitor,('race-a','race-b')))
        self.assertEqual(sorted(r['code'] for r in rows),['OK','VERSION_CONFLICT'])
        with store.Store(self.path) as connection:
            for table in store.FRAMES:
                self.assertEqual(connection.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],1)
            self.assertEqual(audit.run(connection)['receipts'],3)
            with self.assertRaises(sqlite3.IntegrityError):
                connection.db.execute("UPDATE yaw_frames SET data='{}'")
            connection.db.execute("UPDATE cable_states SET data='{}'")
        self.assertEqual(self.cli('audit',status=4)['table'],'cable_states')
        with store.Store(self.path) as connection:
            connection.db.execute('PRAGMA user_version=999')
        self.assertIn('999',self.cli('init',status=4)['detail'])

    def test_input_and_business_rejections(self):
        self.opening()
        send = lambda event,status=2,**data: self.write('scene','step',dict(event_id=event,version=0,beat=1,**data),status=status)
        self.assertEqual(send('healthy-unwind',unwind=True)['code'],'UNWIND_NOT_ALLOWED')
        self.assertEqual(send('stale-incident',restart=True,incident=5)['code'],'STALE_OR_INACTIVE_INCIDENT')
        for event, data in [('floating',dict(request=1.25)),('bad-heading',dict(observation=obs(8,360))),
                            ('both',dict(stop=True,restart=True,incident=1)),('zero-div',dict(request='1/0'))]:
            self.assertEqual(send(event,3,**data)['code'],'INPUT_ERROR')
        stopped = send('stop',0,stop=True,observation=obs())
        self.assertEqual(stopped['reasons'],['OPERATOR_STOP'])
        self.assertEqual(stopped['frames']['drive']['candidate_torque'],'8')
        self.assertEqual(stopped['frames']['drive']['energy'],'0')

    def test_demo_repeat_and_cli_scope(self):
        first = self.cli('demo')
        second = self.cli('demo')
        self.assertEqual(first,second)
        self.assertEqual(len(first['joint']),6)
        self.assertEqual(self.cli('audit')['receipts'],51)
        self.assertEqual(self.write('rotor-normal','step',dict(event_id='wrong-source',version=1,beat=2,
                         observation=obs()),status=2)['code'],'SOURCE_MISMATCH')

    def test_candidate_heat_survives_zero_torque_recalculation(self):
        self.opening(oil=52,bearing=59,cooler_failed=True)
        result = self.write('scene','step',dict(event_id='heat',version=0,beat=1,observation=obs()))
        d = result['frames']['drive']
        self.assertTrue(d['cooler_failed'])
        self.assertEqual(d['reasons'],['LOW_PRESSURE','HOT'])
        self.assertEqual(d['candidate_torque'],'21/5')
        self.assertEqual(d['candidate_temperatures'],['1061/20','1211/20'])
        self.assertEqual(d['bearing']['temperature'],'119/2')
        self.assertEqual((d['torque'],d['energy']),('0','0'))

    def test_frozen_configuration_and_cooling_only_fault(self):
        from unittest.mock import patch
        self.opening(cooler_failed=True)
        with patch('wind_turbine.joint.rules',return_value={'version':55}):
            r = self.write('scene','step',dict(event_id='cool',version=0,beat=1,observation=obs()))
            self.assertEqual(self.cli('audit')['code'],'OK')
        d = r['frames']['drive']
        self.assertEqual((d['cooling'],d['oil']['temperature'],d['energy']),('0','42','24'))
        self.assertTrue(d['cooler_failed'])
        self.assertEqual(r['reasons'],[])
        self.assertEqual(self.cli('joint','show','--scene','scene')['rules_version'],1)
