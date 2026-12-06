import json
import tempfile
import unittest
from contextlib import redirect_stdout
from fractions import Fraction as F
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from wind_turbine import rating, store
from wind_turbine.__main__ import main
from wind_turbine.demo import obs
from wind_turbine.exact import rules


class Rating(unittest.TestCase):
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

    def apply(self, app, status=0):
        path = self.path.with_name('rating.json')
        path.write_text(json.dumps(app))
        return self.cli('rating','apply','--input',str(path),status=status)

    def write(self, scene, action, data, status=0):
        path = self.path.with_name('input.json')
        path.write_text(json.dumps(data))
        return self.cli('joint',action,'--scene',scene,'--input',str(path),status=status)

    def open_scene(self, scene, wind, **initial):
        return self.write(scene,'create',dict(event_id='create',version=0,
                          initial=dict(history={'-1':obs(wind),'0':obs(wind)},**initial)))

    def step(self, scene, beat, wind, request='8'):
        return self.write(scene,'step',dict(event_id=f'step-{beat}',version=beat-1,beat=beat,
                          observation=obs(wind),request=request))

    def voucher(self, name, status=0):
        return self.cli('rating','show','--voucher',name,status=status)

    def redeem(self, name, scene, status=0):
        return self.cli('rating','redeem','--voucher',name,'--scene',scene,status=status)

    def counts(self, table):
        with store.Store(self.path) as connection:
            return connection.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]

    def test_refuted_interval_locates_first_beat_kink(self):
        r = self.apply(dict(application='wide',interval=['8','12'],requests=['8','8'],bound='22'))
        self.assertTrue(r['accepted'])
        self.assertEqual(r['verdict'],'REFUTED')
        self.assertEqual((r['evidence']['wind'],r['evidence']['beat'],r['evidence']['delivered']),
                         ('28/3',1,'184/9'))
        self.assertNotIn('braking',r['evidence'])
        # 提交申请只核算和存证，不替任何联合场景结算
        self.assertEqual(self.counts('scenarios'),0)
        self.assertEqual(self.counts('receipts'),0)
        # 反例风速可以在联合入口重现
        self.open_scene('replay','28/3')
        settled = self.step('replay',1,'28/3')
        self.assertEqual(settled['frames']['drive']['energy'],'184/9')
        shown = self.voucher('wide')
        self.assertEqual((shown['verdict'],shown['usable']),('REFUTED',False))
        self.assertEqual(shown['evidence']['wind'],'28/3')

    def test_refuted_point_interval_locates_second_beat(self):
        r = self.apply(dict(application='point',interval=['11','11'],requests=['8','8'],bound='22'))
        self.assertEqual((r['verdict'],r['evidence']['wind'],r['evidence']['beat'],
                          r['evidence']['delivered']),('REFUTED','11',2,'187/9'))

    def test_issued_exact_touch_and_forward_regression(self):
        touch = self.apply(dict(application='touch',interval=['8','9'],requests=['8','8'],bound='43/2'))
        self.assertEqual(touch['verdict'],'ISSUED')
        self.assertTrue(touch['usable'])
        margin = self.apply(dict(application='margin',interval=['8','9'],requests=['8','8'],bound='20'))
        self.assertEqual(margin['verdict'],'ISSUED')
        again = self.apply(dict(application='touch',interval=['8','9'],requests=['8','8'],bound='43/2'))
        self.assertEqual(again,touch)
        conflict = self.apply(dict(application='touch',interval=['8','9'],requests=['8','8'],bound='21'),status=2)
        self.assertEqual((conflict['code'],conflict['accepted']),('APPLICATION_CONFLICT',False))

    def test_pending_when_prover_cannot_decide(self):
        with patch.object(rating,'FORK_BUDGET',0), patch.object(rating,'MAX_DEPTH',0):
            r = self.apply(dict(application='pending',interval=['8','9'],requests=['8','8'],bound='20'))
        self.assertEqual(r['verdict'],'PENDING')
        self.assertFalse(self.voucher('pending')['usable'])
        self.open_scene('scene',8)
        q = self.redeem('pending','scene')
        self.assertEqual((q['status'],q['redeemable']),('VOUCHER_NOT_ISSUED',False))

    def test_second_beat_kink_touch_and_braking_counterexample(self):
        # 第二拍实绩在风速 32/3 恰好触线 1600/81，可以签发
        touch = self.apply(dict(application='kink',interval=['8','12'],requests=['8','8'],bound='1600/81'))
        self.assertEqual(touch['verdict'],'ISSUED')
        # 下限抬到 184/9：首拍在 28/3 触线，但第二拍在 32/3 只有 1600/81
        short = self.apply(dict(application='short',interval=['8','12'],requests=['8','8'],bound='184/9'))
        self.assertEqual((short['verdict'],short['evidence']['wind'],short['evidence']['beat'],
                          short['evidence']['delivered']),('REFUTED','32/3',2,'1600/81'))
        # 区间含 14 以上：峰值联锁制动，回执带制动原因
        gust = self.apply(dict(application='gust',interval=['13','15'],requests=['8','8'],bound='1'))
        self.assertEqual((gust['verdict'],gust['evidence']['wind'],gust['evidence']['beat']),
                         ('REFUTED','14',1))
        self.assertTrue(gust['evidence']['braking'])
        self.assertIn('GUST',gust['evidence']['reasons'])

    def test_custom_initial_voucher_and_redeem(self):
        r = self.apply(dict(application='warm',interval=['8','9'],requests=['8','8'],bound='20',
                            initial=dict(speed='3',oil='45',bearing='45')))
        self.assertEqual(r['verdict'],'ISSUED')
        self.assertEqual((r['initial']['speed'],r['initial']['oil'],r['initial']['bearing']),('3','45','45'))
        self.open_scene('warm-scene',8,speed=3,oil=45,bearing=45)
        self.step('warm-scene',1,8)
        self.step('warm-scene',2,8)
        q = self.redeem('warm','warm-scene')
        self.assertEqual((q['status'],q['redeemable']),('REDEEMABLE',True))

    def test_symbolic_leaves_track_concrete_trajectory(self):
        config = rules()
        initial = dict(speed='2',oil='40',bearing='40')
        segments = [(F(8),F(28,3)),(F(28,3),F(32,3)),(F(32,3),F(12))]
        leaves = {seg: rating.symbolic_leaves(config,initial,['8','8'],*seg) for seg in segments}
        for i in range(81):
            w = F(8)+F(i,20)
            beats = rating.simulate(config,initial,['8','8'],w)
            seg = next(s for s in segments if s[0] <= w <= s[1])
            self.assertTrue(any(
                (leaf['braking'][0] and beats[0]['braking']) or
                (not leaf['braking'][0] and rating.peval(leaf['energy'][0],w) == beats[0]['energy']
                 and rating.peval(leaf['energy'][1],w) == beats[1]['energy'])
                for leaf in leaves[seg]), f'no leaf matches concrete trajectory at {w}')

    def test_simulate_matches_reference_values(self):
        config = rules()
        initial = dict(speed='2',oil='40',bearing='40')
        beats = rating.simulate(config,initial,['8','8'],F(28,3))
        self.assertEqual(str(beats[0]['energy']),'184/9')
        beats = rating.simulate(config,initial,['8','8'],F(11))
        self.assertEqual((str(beats[0]['energy']),str(beats[1]['energy'])),('68/3','187/9'))
        beats = rating.simulate(config,initial,['8','8'],F(8))
        self.assertEqual((str(beats[0]['energy']),str(beats[1]['energy'])),('24','152/5'))
        for i in range(33):
            for beat in rating.simulate(config,initial,['8','8'],F(8)+F(i,32)):
                self.assertFalse(beat['braking'])
                self.assertGreaterEqual(beat['energy'],F(43,2))

    def test_redemption_requires_one_constant_wind(self):
        self.apply(dict(application='voucher',interval=['8','9'],requests=['8','8'],bound='43/2'))
        # 场景 A：首拍风速 8，第二拍风速 9，不在同一恒风下
        self.open_scene('scene-a',8)
        first = self.step('scene-a',1,8)
        self.assertEqual(first['frames']['drive']['energy'],'24')
        q1 = self.redeem('voucher','scene-a')
        self.assertEqual((q1['beats']['1']['status'],q1['beats']['1']['energy']),('checked','24'))
        self.assertEqual((q1['status'],q1['beats']['2']['status']),('INCOMPLETE','missing'))
        second = self.step('scene-a',2,9)
        self.assertEqual(second['frames']['drive']['energy'],'54169/1800')
        q2 = self.redeem('voucher','scene-a')
        self.assertEqual((q2['beats']['1']['status'],q2['beats']['1']['energy']),('checked','24'))
        self.assertEqual(q2['beats']['2']['energy'],'54169/1800')
        self.assertEqual((q2['status'],q2['redeemable']),('NOT_REDEEMABLE',False))
        self.assertIn('WIND_NOT_CONSTANT',q2['reasons'])
        self.step('scene-a',3,9)
        q3 = self.redeem('voucher','scene-a')
        self.assertEqual((q3['status'],q3['beats']['1']['energy']),('NOT_REDEEMABLE','24'))
        # 场景 B：两拍都报 8，同一恒风，走完核销
        self.open_scene('scene-b',8)
        self.step('scene-b',1,8)
        settled = self.step('scene-b',2,8)
        self.assertEqual(settled['frames']['drive']['energy'],'152/5')
        qb = self.redeem('voucher','scene-b')
        self.assertEqual((qb['status'],qb['redeemable'],qb['constant_wind']),('REDEEMABLE',True,'8'))
        self.assertEqual((qb['beats']['1']['energy'],qb['beats']['2']['energy']),('24','152/5'))
        self.assertEqual(qb['reasons'],[])
        self.assertEqual(self.cli('audit')['code'],'OK')

    def test_redemption_rejects_mismatched_opening(self):
        self.apply(dict(application='strict',interval=['8','9'],requests=['8','8'],bound='20'))
        self.open_scene('scene-c',8,oil=50)
        self.step('scene-c',1,8)
        q = self.redeem('strict','scene-c')
        self.assertEqual((q['status'],q['redeemable']),('INITIAL_MISMATCH',False))
        self.assertIn('oil',q['mismatched'])
        self.open_scene('scene-r',8)
        self.step('scene-r',1,8,request='7')
        self.step('scene-r',2,8)
        q = self.redeem('strict','scene-r')
        self.assertEqual((q['status'],q['beats']['1']['status']),('NOT_REDEEMABLE','failed'))
        self.assertIn('REQUEST_MISMATCH',q['reasons'])
        self.assertEqual(self.redeem('strict','missing-scene',status=2)['code'],'SCENE_NOT_FOUND')
        self.assertEqual(self.voucher('unknown',status=2)['code'],'VOUCHER_NOT_FOUND')
        self.assertEqual(self.redeem('unknown','scene-c',status=2)['code'],'VOUCHER_NOT_FOUND')

    def test_verdicts_survive_close_and_reopen(self):
        self.apply(dict(application='kept',interval=['8','9'],requests=['8','8'],bound='43/2'))
        self.apply(dict(application='lost',interval=['8','12'],requests=['8','8'],bound='22'))
        self.open_scene('scene-k',8)
        self.step('scene-k',1,8)
        self.step('scene-k',2,8)
        # 每个 cli 调用都重新打开数据库；再显式关库重开核对一次
        with store.Store(self.path) as reopened:
            shown = rating.show(reopened,'kept')
            self.assertEqual((shown['verdict'],shown['usable']),('ISSUED',True))
            refuted = rating.show(reopened,'lost')
            self.assertEqual((refuted['verdict'],refuted['evidence']['delivered']),('REFUTED','184/9'))
            q = rating.redeem(reopened,'kept','scene-k')
            self.assertEqual((q['status'],q['beats']['2']['energy']),('REDEEMABLE','152/5'))
        with store.Store(self.path) as again:
            self.assertEqual(rating.show(again,'kept')['verdict'],'ISSUED')
            self.assertEqual(rating.redeem(again,'kept','scene-k')['status'],'REDEEMABLE')


if __name__ == '__main__':
    unittest.main()
