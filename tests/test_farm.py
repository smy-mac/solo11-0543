import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from wind_turbine.__main__ import main

ROOT = Path(__file__).resolve().parents[1]


class Farm(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)/'farm.db'
        self.assertEqual(self.cli('init'), {'code':'OK','schema':1})

    def cli(self, *args, status=0):
        with redirect_stdout(StringIO()) as output:
            code = main(['--db',str(self.path),*args])
        self.assertEqual(code,status,output.getvalue())
        return json.loads(output.getvalue())

    def joint(self, scene, action, data, status=0):
        path = self.path.with_name('joint-input.json')
        path.write_text(json.dumps(data))
        return self.cli('joint',action,'--scene',scene,'--input',str(path),status=status)

    def farm(self, action, data, status=0):
        path = self.path.with_name('farm-input.json')
        path.write_text(json.dumps(data))
        return self.cli('farm',action,'--input',str(path),status=status)

    def open_scene(self, scene, **initial):
        opening = dict(initial)
        opening.setdefault('history',{'-1':dict(speed=8,direction=0),'0':dict(speed=8,direction=0)})
        return self.joint(scene,'create',dict(event_id=f'create-{scene}',version=0,initial=opening))

    def slip_input(self, **overrides):
        base = dict(slip='slip-1', scenes=dict(A='turbo-a',B='turbo-b'),
                    inflow={side:{'1':dict(speed=8,direction=0),'2':dict(speed=8,direction=0)} for side in ('A','B')},
                    levels=dict(A=[0,4,8],B=[0,4,8]), request2=dict(A=8,B=8),
                    feeder=dict(beat1=dict(min=14,max=26),beat2=dict(min=58)))
        base.update(overrides)
        return base

    def signed(self, **overrides):
        self.open_scene('turbo-a')
        self.open_scene('turbo-b')
        return self.farm('sign',self.slip_input(**overrides))

    def test_sign_grants_pair_authorization(self):
        result = self.signed()
        self.assertTrue(result['accepted'])
        self.assertEqual(result['authorization'],'PAIR')
        self.assertEqual(result['status'],'SIGNED')
        grants = {(g['A'],g['B']) for g in result['grants']}
        self.assertEqual(grants,{('0','4'),('0','8'),('4','0'),('8','0')})
        self.assertEqual(len(result['evaluated']),9)
        rejected = {(e['requests']['A'],e['requests']['B']):e for e in result['evaluated'] if not e['granted']}
        self.assertEqual((rejected[('4','4')]['beat1'],rejected[('4','4')]['beat2']),('26','10959/200'))
        self.assertEqual(rejected[('4','4')]['reason'],'FEEDER_BEAT2_MIN')
        self.assertEqual(rejected[('0','0')]['reason'],'FEEDER_BEAT1_RANGE')
        for scene in ('turbo-a','turbo-b'):
            snapshot = self.cli('joint','show','--scene',scene)
            self.assertEqual((snapshot['beat'],snapshot['version']),(0,0))
            self.assertEqual(snapshot['frames'],{'rotor':[],'yaw':[],'drive':[]})
        self.assertEqual(self.farm('sign',self.slip_input()),result)
        conflict = self.farm('sign',self.slip_input(request2=dict(A=4,B=4)),status=2)
        self.assertEqual(conflict['code'],'SLIP_CONFLICT')
        self.assertEqual(self.cli('audit')['code'],'OK')

    def test_post_rejects_unauthorized_pair_then_settles_both_beats(self):
        self.signed()
        early = self.farm('post',dict(slip='slip-1',beat=2),status=2)
        self.assertEqual(early['code'],'SLIP_STATE')
        refused = self.farm('post',dict(slip='slip-1',beat=1,requests=dict(A=4,B=4)),status=2)
        self.assertEqual(refused['code'],'PAIR_NOT_AUTHORIZED')
        for scene in ('turbo-a','turbo-b'):
            snapshot = self.cli('joint','show','--scene',scene)
            self.assertEqual((snapshot['beat'],snapshot['version']),(0,0))
            self.assertEqual(snapshot['frames']['drive'],[])
        first = self.farm('post',dict(slip='slip-1',beat=1,requests=dict(A=0,B=4)))
        self.assertEqual(first['feeder'],'14')
        self.assertFalse(first['wake'])
        self.assertEqual(first['downstream'],dict(speed='8',direction='0'))
        self.assertEqual(first['scenes']['A']['frames']['drive']['energy'],'0')
        self.assertEqual(first['scenes']['B']['frames']['drive']['energy'],'14')
        mid = self.cli('farm','show','--slip','slip-1')
        self.assertEqual((mid['status'],mid['chosen']),('BEAT1',{'A':'0','B':'4'}))
        self.assertEqual(mid['postings'][0]['feeder'],'14')
        second = self.farm('post',dict(slip='slip-1',beat=2))
        self.assertEqual(second['status'],'CLOSED')
        self.assertEqual(second['feeder'],'316/5')
        self.assertTrue(second['wake'])
        self.assertEqual(second['downstream']['speed'],'2')
        late = self.farm('post',dict(slip='slip-1',beat=3),status=2)
        self.assertEqual(late['code'],'SLIP_STATE')
        b = self.cli('joint','show','--scene','turbo-b')
        self.assertEqual([f['energy'] for f in b['frames']['drive']],['14','156/5'])
        window = b['frames']['rotor'][1]['window']
        self.assertEqual(window['mean'],'6')
        self.assertEqual([o['speed'] for o in window['observations']],['8','8','2'])
        a = self.cli('joint','show','--scene','turbo-a')
        self.assertEqual([f['energy'] for f in a['frames']['drive']],['0','32'])
        self.assertEqual(self.cli('audit')['code'],'OK')

    def test_post_alternate_pair_continues_from_actual_state(self):
        self.signed()
        first = self.farm('post',dict(slip='slip-1',beat=1,requests=dict(A=4,B=0)))
        self.assertEqual(first['feeder'],'14')
        self.assertTrue(first['wake'])
        self.assertEqual(first['downstream']['speed'],'2')
        b = self.cli('joint','show','--scene','turbo-b','--beat','1')
        self.assertEqual(b['frames']['rotor'][0]['window']['observations'][-1]['speed'],'2')
        second = self.farm('post',dict(slip='slip-1',beat=2))
        self.assertEqual(second['feeder'],'296/5')
        b = self.cli('joint','show','--scene','turbo-b')
        self.assertEqual(b['frames']['rotor'][1]['window']['mean'],'4')
        a = self.cli('joint','show','--scene','turbo-a')
        self.assertEqual([f['energy'] for f in a['frames']['drive']],['14','156/5'])
        self.assertEqual(self.cli('audit')['code'],'OK')

    def test_stale_slip_rejected_and_fault_retained(self):
        self.signed()
        fault = self.joint('turbo-a','service',dict(event_id='fault-1',version=0,component='pump',operation='fault'))
        self.assertTrue(fault['accepted'])
        refused = self.farm('post',dict(slip='slip-1',beat=1,requests=dict(A=0,B=4)),status=2)
        self.assertEqual(refused['code'],'SLIP_STALE')
        a = self.cli('joint','show','--scene','turbo-a')
        self.assertEqual(a['current']['oil_circuits']['oil']['pump'],'FAILED')
        self.assertEqual((a['beat'],a['version']),(0,1))
        self.assertEqual(a['frames']['drive'],[])
        b = self.cli('joint','show','--scene','turbo-b')
        self.assertEqual((b['beat'],b['version']),(0,0))
        self.assertEqual(b['frames']['drive'],[])
        self.assertEqual(self.cli('audit')['code'],'OK')

    def test_second_beat_requires_slip_continuity(self):
        self.signed()
        self.farm('post',dict(slip='slip-1',beat=1,requests=dict(A=0,B=4)))
        direct = self.joint('turbo-a','step',dict(event_id='direct-2',version=1,beat=2,
                            observation=dict(speed=8,direction=0),request=8))
        self.assertTrue(direct['accepted'])
        refused = self.farm('post',dict(slip='slip-1',beat=2),status=2)
        self.assertEqual(refused['code'],'SLIP_STALE')
        b = self.cli('joint','show','--scene','turbo-b')
        self.assertEqual(b['beat'],1)
        self.assertEqual(self.cli('audit')['code'],'OK')

    def test_sign_refused_when_no_pair_can_honor_feeder(self):
        self.open_scene('turbo-a')
        self.open_scene('turbo-b')
        refused = self.farm('sign',self.slip_input(feeder=dict(beat1=dict(min=14,max=26),beat2=dict(min=1000))),status=2)
        self.assertEqual(refused['code'],'NO_VIABLE_PAIR')
        self.assertEqual(self.cli('farm','show','--slip','slip-1',status=2)['code'],'SLIP_NOT_FOUND')

    def test_sign_requires_matching_beats_and_unrecorded_beats(self):
        self.open_scene('turbo-a')
        self.open_scene('turbo-b')
        wrong_keys = self.slip_input(inflow={side:{'2':dict(speed=8,direction=0),'3':dict(speed=8,direction=0)} for side in ('A','B')})
        self.assertEqual(self.farm('sign',wrong_keys,status=2)['code'],'INFLOW_BEAT_MISMATCH')
        self.joint('turbo-b','observe',dict(event_id='pre-1',version=0,beat=1,observation=dict(speed=8,direction=0)))
        self.assertEqual(self.farm('sign',self.slip_input(),status=2)['code'],'OBSERVATION_PRE_RECORDED')
        self.joint('turbo-a','step',dict(event_id='solo-1',version=0,beat=1,observation=dict(speed=8,direction=0)))
        self.assertEqual(self.farm('sign',self.slip_input(),status=2)['code'],'BEAT_MISMATCH')
        self.assertEqual(self.farm('sign',self.slip_input(scenes=dict(A='turbo-a',B='missing')),status=2)['code'],'SCENE_NOT_FOUND')
        too_many = self.slip_input(levels=dict(A=[0,1,2,3,4,5],B=[0]))
        self.assertEqual(self.farm('sign',too_many,status=3)['code'],'INPUT_ERROR')

    def test_wake_follows_delivered_torque_not_request(self):
        self.open_scene('turbo-a',history={'-1':dict(speed=0,direction=0),'0':dict(speed=0,direction=0)})
        self.open_scene('turbo-b')
        plan = self.slip_input(inflow={'A':{'1':dict(speed=0,direction=0),'2':dict(speed=0,direction=0)},
                                       'B':{'1':dict(speed=8,direction=0),'2':dict(speed=8,direction=0)}},
                               levels=dict(A=[4],B=[0]),request2=dict(A=0,B=0),
                               feeder=dict(beat1=dict(min=0,max=1000),beat2=dict(min=0)))
        signed = self.farm('sign',plan)
        self.assertEqual({(g['A'],g['B']) for g in signed['grants']},{('4','0')})
        first = self.farm('post',dict(slip='slip-1',beat=1,requests=dict(A=4,B=0)))
        self.assertEqual(first['scenes']['A']['frames']['drive']['torque'],'0')
        self.assertFalse(first['wake'])
        self.assertEqual(first['downstream']['speed'],'8')
        b = self.cli('joint','show','--scene','turbo-b','--beat','1')
        self.assertEqual(b['frames']['rotor'][0]['window']['observations'][-1]['speed'],'8')

    def test_wake_drop_floors_at_zero(self):
        self.signed(inflow={'A':{'1':dict(speed=8,direction=0),'2':dict(speed=8,direction=0)},
                            'B':{'1':dict(speed=5,direction=0),'2':dict(speed=8,direction=0)}},
                    levels=dict(A=[8],B=[0]),request2=dict(A=0,B=0),
                    feeder=dict(beat1=dict(min=0,max=1000),beat2=dict(min=0)))
        first = self.farm('post',dict(slip='slip-1',beat=1,requests=dict(A=8,B=0)))
        self.assertTrue(first['wake'])
        self.assertEqual(first['downstream']['speed'],'0')
        b = self.cli('joint','show','--scene','turbo-b','--beat','1')
        self.assertEqual(b['frames']['rotor'][0]['window']['observations'][-1]['speed'],'0')
