"""轴系疲劳查询与试拍办理的回归用例。

全部使用本地 SQLite（wind_turbine.store.Store）与标准库 unittest，覆盖验收
叙述：默认健康机、风速/风向恒为 8/0，原入口依次请求 8、4、6 得到载荷
8、12、10（未闭合折算 10、已闭合 0）；请求 2 的第四拍试拍载荷 14，整段
雨流合计 22（闭合 4 + 半循环 18）；上限 21 拒办；精确办法在 24 核签、
保守上界 30 在 24 暂缓；上限 30 时两种办法都办成第四拍；关库重开与原事件
重送损伤不变；操作员停车载荷 -48 后闭合仍为 4、两个半循环合计 1940。
"""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from fractions import Fraction as F
from io import StringIO
from pathlib import Path

from wind_turbine import audit, fatigue, joint
from wind_turbine.__main__ import main
from wind_turbine.inputs import normalize
from wind_turbine.store import Store


def obs(speed=8, direction=0):
    return dict(speed=speed, direction=direction)


class FatigueRegression(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)
        self.path = self.work / 'fatigue.sqlite'
        with Store(self.path) as store:
            store.init()

    # -- 辅助 -------------------------------------------------------------

    def write_input(self, name, payload):
        path = self.work / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def cli(self, *args):
        """调用 CLI，返回 (退出码, 解析后的 JSON)。"""
        with redirect_stdout(StringIO()) as output:
            code = main(['--db', str(self.path), *args])
        text = output.getvalue().strip()
        return code, json.loads(text) if text else None

    def seed_three_beats(self, store, scene='shaft'):
        """默认健康机：期初 -1/0 两条 8/0 观测，之后三拍均内联 8/0 观测。"""
        created = joint.submit(store, scene, 'create', dict(
            event_id='create', version=0,
            initial=dict(history={'-1': obs(), '0': obs()})))
        self.assertTrue(created['accepted'], created)
        raws = []
        for beat, request, event in [(1, 8, 'step-1'), (2, 4, 'step-2'), (3, 6, 'step-3')]:
            raw = dict(event_id=event, version=beat - 1, beat=beat,
                       observation=obs(), request=request)
            result = joint.submit(store, scene, 'step', raw)
            self.assertTrue(result['accepted'], result)
            raws.append(raw)
        return raws

    def fourth_raw(self, event='trial-4', version=3):
        return dict(event_id=event, version=version, beat=4,
                    observation=obs(), request=2)

    def frame_counts(self, store, scene):
        rotor = store.db.execute(
            'SELECT COUNT(*) FROM rotor_frames WHERE scene=?', (scene,)).fetchone()[0]
        drive = store.db.execute(
            'SELECT COUNT(*) FROM drive_frames WHERE scene=?', (scene,)).fetchone()[0]
        receipts = store.db.execute(
            'SELECT COUNT(*) FROM receipts WHERE scene=?', (scene,)).fetchone()[0]
        return rotor, drive, receipts

    # -- 验收主叙述：精确办法 + 关库重开 + 原事件重送 + 停车 ----------------

    def test_acceptance_narrative_exact_trial_reopen_resend_and_stop(self):
        scene = 'shaft'
        with Store(self.path) as store:
            self.seed_three_beats(store, scene)

            query = fatigue.query(store, scene)
            self.assertEqual([p['load'] for p in query['points']],
                             [F(8), F(12), F(10)])
            self.assertEqual(query['turning_points'], [F(8), F(12), F(10)])
            self.assertEqual(query['closed_damage'], 0)
            self.assertEqual(query['half_damage'], 10)
            self.assertEqual(query['total_damage'], 10)
            self.assertEqual(self.frame_counts(store, scene)[:2], (3, 3))

            raw4 = self.fourth_raw()

            # 上限 21：整段精确折算 22 > 21，拒办；拍号/版本不动，无试算实绩。
            rejected = fatigue.trial_submit(store, scene, raw4, 21, method='exact')
            self.assertFalse(rejected['accepted'])
            self.assertFalse(rejected['posted'])
            self.assertEqual(rejected['code'], 'TRIAL_DAMAGE_LIMIT')
            self.assertEqual(rejected['decision'], 'REJECT_LIMIT')
            self.assertEqual(rejected['prospective_load'], F(14))
            self.assertEqual(rejected['exact_total'], F(22))
            self.assertEqual(rejected['exact_closed_damage'], F(4))
            self.assertEqual(rejected['exact_half_damage'], F(18))
            self.assertEqual(rejected['upper_bound'], F(30))
            row = store.scene(scene)
            self.assertEqual((row['beat'], row['version']), (3, 3))
            self.assertEqual(self.frame_counts(store, scene)[:2], (3, 3))
            self.assertIsNone(store.db.execute(
                'SELECT 1 FROM receipts WHERE scene=? AND event=?',
                (scene, 'trial-4')).fetchone())

            # 上限 24：精确折算 22 在限内，可核签（仅核定，不办拍）。
            approved24 = fatigue.assess(store, scene, raw4, 24, method='exact')
            self.assertTrue(approved24['approved'])
            self.assertEqual(approved24['decision'], 'APPROVE')
            self.assertEqual(approved24['exact_total'], F(22))
            self.assertEqual(approved24['upper_bound'], F(30))
            # 等于上限也可以办理（精确口径 22 == cap 22）。
            self.assertTrue(fatigue.assess(store, scene, raw4, 22, method='exact')['approved'])

            # 同一笔请求的保守上界是 30；cap 24 走 bound 办法应暂缓并给出上界，
            # 且不得报成已经证实超限。
            held24 = fatigue.assess(store, scene, raw4, 24, method='bound')
            self.assertFalse(held24['approved'])
            self.assertEqual(held24['decision'], 'HOLD_BOUND')
            self.assertEqual(held24['upper_bound'], F(30))
            self.assertEqual(held24['exact_total'], F(22))
            self.assertIn('保守上界', held24['adjudication_basis'])
            self.assertEqual(store.scene(scene)['beat'], 3)

            # 实际入口选定精确办法；上限 30 时办成第四拍。
            done = fatigue.trial_submit(store, scene, raw4, 30, method='exact')
            self.assertTrue(done['accepted'], done)
            self.assertTrue(done['posted'])
            self.assertEqual(done['code'], 'OK')
            self.assertEqual(fatigue.DEFAULT_METHOD, fatigue.EXACT)
            self.assertIn('精确四点雨流', done['adjudication_basis'])

            after4 = fatigue.query(store, scene)
            self.assertEqual([p['load'] for p in after4['points']],
                             [F(8), F(12), F(10), F(14)])
            self.assertEqual(after4['closed_damage'], F(4))
            self.assertEqual(after4['half_damage'], F(18))
            self.assertEqual(after4['total_damage'], F(22))
            self.assertEqual([c['range'] for c in after4['closed_cycles']], [F(2)])
            self.assertEqual([c['damage'] for c in after4['closed_cycles']], [F(4)])
            self.assertEqual([c['range'] for c in after4['half_cycles']], [F(6)])
            self.assertEqual([c['damage'] for c in after4['half_cycles']], [F(18)])
            self.assertEqual(self.frame_counts(store, scene)[:2], (4, 4))
            original_receipt = json.loads(store.db.execute(
                'SELECT result FROM receipts WHERE scene=? AND event=?',
                (scene, 'trial-4')).fetchone()[0])

        # 关库重开：老场景留下的成对实绩仍可查询，损伤不变。
        with Store(self.path) as reopened:
            reopened_query = fatigue.query(reopened, scene)
            self.assertEqual(reopened_query['total_damage'], F(22))
            self.assertEqual((reopened_query['closed_damage'], reopened_query['half_damage']),
                             (F(4), F(18)))

            # 用原事件按原联合入口重送第四拍：取回原实绩，不产生新点。
            resent = joint.submit(reopened, scene, 'step', raw4)
            self.assertTrue(resent['accepted'])
            self.assertEqual(resent, original_receipt)
            self.assertEqual(fatigue.query(reopened, scene)['total_damage'], F(22))
            self.assertEqual(self.frame_counts(reopened, scene)[:2], (4, 4))

            # 原入口办理操作员停车；制动转矩 64，载荷 = 16 - 0 - 64 = -48。
            stop_raw = dict(event_id='stop-5', version=4, beat=5,
                            stop=True, observation=obs())
            stopped = joint.submit(reopened, scene, 'step', stop_raw)
            self.assertTrue(stopped['accepted'], stopped)
            stop_point = fatigue.load_series(reopened, scene)[0][-1]
            self.assertEqual(stop_point['beat'], 5)
            self.assertEqual(stop_point['load'], F(-48))

            after_stop = fatigue.query(reopened, scene)
            self.assertEqual([p['load'] for p in after_stop['points']],
                             [F(8), F(12), F(10), F(14), F(-48)])
            self.assertEqual(after_stop['closed_damage'], F(4))
            self.assertEqual(after_stop['half_damage'], F(1940))
            self.assertEqual(after_stop['total_damage'], F(1944))
            self.assertEqual([c['range'] for c in after_stop['half_cycles']],
                             [F(6), F(62)])
            self.assertEqual([c['damage'] for c in after_stop['half_cycles']],
                             [F(18), F(1922)])

            # 所有回执（含试拍办理的第四拍、停车拍）都能在新临时库重算审计通过。
            self.assertEqual(audit.run(reopened)['code'], 'OK')

    # -- 保守上界办法：cap24 暂缓、cap30 等值办成，查询仍报精确损伤 ----------

    def test_bound_method_hold_at_24_and_approve_at_equality_30(self):
        scene = 'bound-way'
        with Store(self.path) as store:
            self.seed_three_beats(store, scene)
            raw4 = self.fourth_raw(event='bound-4')

            held = fatigue.trial_submit(store, scene, raw4, 24, method='bound')
            self.assertFalse(held['accepted'])
            self.assertFalse(held['posted'])
            self.assertEqual(held['code'], 'TRIAL_BOUND_HOLD')
            self.assertEqual(held['decision'], 'HOLD_BOUND')
            self.assertEqual(held['upper_bound'], F(30))
            self.assertEqual(held['exact_total'], F(22))
            self.assertEqual(store.scene(scene)['beat'], 3)
            self.assertEqual(self.frame_counts(store, scene)[:2], (3, 3))

            # 上界 30 == 上限 30：等于上限可以办理。
            done = fatigue.trial_submit(store, scene, raw4, 30, method='bound')
            self.assertTrue(done['accepted'], done)
            self.assertTrue(done['posted'])
            self.assertEqual(done['code'], 'OK')

            exact = fatigue.query(store, scene)
            self.assertEqual((exact['closed_damage'], exact['half_damage'],
                              exact['total_damage']), (F(4), F(18), F(22)))

            # 试拍入口按原事件重送也取回原实绩（幂等）。
            again = fatigue.trial_submit(store, scene, raw4, 30, method='bound')
            self.assertTrue(again['accepted'])
            self.assertEqual(again['receipt'], done['receipt'])
            self.assertEqual(fatigue.query(store, scene)['total_damage'], F(22))

    # -- 观测补录、维修、重送回执都不产生载荷点 ----------------------------

    def test_observations_service_and_resend_add_no_load_points(self):
        scene = 'no-new-points'
        with Store(self.path) as store:
            self.seed_three_beats(store, scene)

            # 重送第三拍原事件：返回原回执，序列不变。
            resend3 = joint.submit(store, scene, 'step', dict(
                event_id='step-3', version=2, beat=3, observation=obs(), request=6))
            self.assertTrue(resend3['accepted'])

            # 对当前待结算的第四拍做观测补录（新事件标识），不产生帧/载荷点。
            observed = joint.submit(store, scene, 'observe', dict(
                event_id='wind-4-supplement', version=3, beat=4, observation=obs()))
            self.assertTrue(observed['accepted'], observed)

            # 维修登记（冷却器故障）只改当前状态与版本，不推进拍号、不产生点。
            serviced = joint.submit(store, scene, 'service', dict(
                event_id='service-cooler', version=4,
                component='cooler', operation='fault'))
            self.assertTrue(serviced['accepted'], serviced)

            query = fatigue.query(store, scene)
            self.assertEqual([p['beat'] for p in query['points']], [1, 2, 3])
            self.assertEqual([p['load'] for p in query['points']],
                             [F(8), F(12), F(10)])
            rotor_count, drive_count, receipt_count = self.frame_counts(store, scene)
            self.assertEqual((rotor_count, drive_count), (3, 3))
            self.assertEqual(receipt_count, 6)  # create + 3 steps + observe + service
            self.assertEqual(store.scene(scene)['beat'], 3)

    # -- 核定/过账同一状态同一输入：中间报送改版本后旧结果不得过账 -----------

    def test_stale_version_between_assessment_and_post_is_rejected(self):
        scene = 'version-guard'
        with Store(self.path) as store:
            self.seed_three_beats(store, scene)
            raw4 = self.fourth_raw(event='stale-4')
            data = normalize('step', raw4, 'joint')

            assessment = fatigue.evaluate_data(store, scene, data, 30, method='exact')
            self.assertEqual(assessment['code'], 'OK')
            self.assertTrue(assessment['approved'])
            self.assertEqual(assessment['scene_version'], 3)
            self.assertTrue(assessment['version_match'])

            # 核定之后、过账之前，另有一笔观测补录把场景版本从 3 推到 4。
            intervening = joint.submit(store, scene, 'observe', dict(
                event_id='wind-4-intervening', version=3, beat=4, observation=obs()))
            self.assertTrue(intervening['accepted'], intervening)
            self.assertEqual(store.scene(scene)['version'], 4)

            # 拿核定所用的同一笔旧输入过账：写事务内版本复核必须拦下。
            posted = fatigue.post_step(store, scene, data)
            self.assertFalse(posted['accepted'])
            self.assertEqual(posted['code'], 'VERSION_CONFLICT')
            self.assertEqual(store.scene(scene)['beat'], 3)
            self.assertEqual(store.db.execute(
                'SELECT COUNT(*) FROM drive_frames WHERE scene=? AND beat=4',
                (scene,)).fetchone()[0], 0)
            self.assertEqual(fatigue.query(store, scene)['total_damage'], F(10))

    # -- 纯雨流规则的边界 ---------------------------------------------------

    def test_rainflow_merges_equals_and_keeps_monotonic_endpoints(self):
        self.assertEqual(fatigue.turning_points([1, 1, 2, 2, 3, 3]), [F(1), F(3)])
        self.assertEqual(fatigue.turning_points([3, 2, 2, 1]), [F(3), F(1)])
        # 四点等幅平局按“不大于”闭合中间段。
        report = fatigue.damage_report([0, 10, 0, 10])
        self.assertEqual([c['range'] for c in report['closed_cycles']], [F(10)])
        self.assertEqual(report['closed_damage'], F(100))
        self.assertEqual(report['half_damage'], F(50))
        self.assertEqual(report['total_damage'], F(150))
        # 精确有理数不被浮点破坏：|56/3-8|=32/3，|10-56/3|=26/3。
        fractional = fatigue.damage_report([F(8), F(56, 3), F(10)])
        self.assertEqual(fractional['half_damage'],
                         (F(32, 3) ** 2 + F(26, 3) ** 2) / 2)
        self.assertEqual(fractional['half_damage'], F(850, 9))
        # 上界公式：跨度 × 转折总变差 / 2。
        self.assertEqual(fatigue.conservative_bound([8, 12, 10, 14]), F(30))

    # -- CLI 端到端 ---------------------------------------------------------

    def test_cli_fatigue_query_and_trial(self):
        scene = 'cli-shaft'
        create = self.write_input('create.json', dict(
            event_id='create', version=0,
            initial=dict(history={'-1': obs(), '0': obs()})))
        code, payload = self.cli('joint', 'create', '--scene', scene,
                                 '--input', str(create))
        self.assertEqual(code, 0)
        self.assertTrue(payload['accepted'])
        for beat, request in [(1, 8), (2, 4), (3, 6)]:
            path = self.write_input(f'step-{beat}.json', dict(
                event_id=f'cli-step-{beat}', version=beat - 1, beat=beat,
                observation=obs(), request=request))
            code, payload = self.cli('joint', 'step', '--scene', scene,
                                     '--input', str(path))
            self.assertEqual(code, 0, payload)
            self.assertTrue(payload['accepted'])

        code, query = self.cli('fatigue', 'query', '--scene', scene)
        self.assertEqual(code, 0)
        self.assertEqual(query['closed_damage'], '0')
        self.assertEqual(query['half_damage'], '10')
        self.assertEqual([p['load'] for p in query['points']], ['8', '12', '10'])

        trial = self.write_input('trial-4.json', self.fourth_raw(event='cli-trial-4'))

        code, rejected = self.cli('fatigue', 'trial', '--scene', scene,
                                  '--input', str(trial), '--cap', '21')
        self.assertEqual(code, 2)
        self.assertEqual(rejected['code'], 'TRIAL_DAMAGE_LIMIT')
        self.assertEqual(rejected['exact_total'], '22')
        self.assertEqual(rejected['upper_bound'], '30')

        code, held = self.cli('fatigue', 'trial', '--scene', scene,
                               '--input', str(trial), '--cap', '24', '--method', 'bound')
        self.assertEqual(code, 2)
        self.assertEqual(held['code'], 'TRIAL_BOUND_HOLD')
        self.assertEqual(held['upper_bound'], '30')
        self.assertEqual(held['exact_total'], '22')

        code, done = self.cli('fatigue', 'trial', '--scene', scene,
                              '--input', str(trial), '--cap', '30', '--method', 'exact')
        self.assertEqual(code, 0, done)
        self.assertEqual(done['code'], 'OK')
        self.assertTrue(done['accepted'])
        self.assertEqual(done['prospective_load'], '14')

        code, after = self.cli('fatigue', 'query', '--scene', scene)
        self.assertEqual(code, 0)
        self.assertEqual(after['closed_damage'], '4')
        self.assertEqual(after['half_damage'], '18')
        self.assertEqual(after['total_damage'], '22')

        # 非法上限是输入错误（退出码 3），且不产生任何办理。
        bad_cap = self.work / 'bad-cap.json'
        bad_cap.write_text('not-a-cap', encoding='utf-8')
        with redirect_stdout(StringIO()):
            code = main(['--db', str(self.path), 'fatigue', 'trial', '--scene', scene,
                         '--input', str(trial), '--cap', 'abc'])
        self.assertEqual(code, 3)


if __name__ == '__main__':
    unittest.main()
