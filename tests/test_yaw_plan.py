import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from wind_turbine import store, yaw_plan
from wind_turbine.__main__ import main
from wind_turbine.exact import Rejected


def work_order(event, minimum):
    return dict(event_id=event, version=0, horizon=2,
                trajectories=[
                    dict(name='east',
                         weather=[dict(speed='8', direction=0), dict(speed='8', direction=50)]),
                    dict(name='west',
                         weather=[dict(speed='8', direction=0), dict(speed='8', direction=310)])],
                options=['-10', '-5', '0', '5', '10'], request='8', minimum=minimum)


class YawPlan(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'plan.db'
        self.assertEqual(self.cli('init'), {'code': 'OK', 'schema': 1})
        self.write('create', dict(event_id='create', version=0, initial=dict(
            heading=0, twist=25, speed=4, oil=40, bearing=40, pitches=[0, 0, 0],
            history={'-1': dict(speed='8', direction=0), '0': dict(speed='8', direction=0)})))

    def cli(self, *args, status=0):
        output = StringIO()
        with redirect_stdout(output):
            code = main(['--db', str(self.path), *args])
        self.assertEqual(code, status, output.getvalue())
        return json.loads(output.getvalue())

    def write(self, action, data, status=0):
        path = self.path.with_name('input.json')
        path.write_text(json.dumps(data))
        return self.cli('joint', action, '--scene', 'wt', '--input', str(path), status=status)

    def open_store(self):
        return store.Store(self.path)

    def test_maximin_recommendation_tradeoffs_and_pareto(self):
        result = self.write('plan', work_order('wo-42', '42'))
        self.assertEqual(result['code'], 'OK')
        self.assertEqual(result['recommendation']['basis'], 'MAXIMIN')
        self.assertEqual(result['recommendation']['first_command'], '-5')
        self.assertEqual(result['recommendation']['totals'],
                         {'east': '48', 'west': '176/3'})
        # 只有 -5 与 -10 两套安排互不支配。
        self.assertEqual(result['pareto_arrangements'], 2)
        pareto = {p['first_command']: p['totals'] for p in result['pareto']}
        self.assertEqual(pareto['-10'], {'east': '128/3', 'west': '312/5'})
        self.assertEqual(pareto['-5'], {'east': '48', 'west': '176/3'})
        # 值班员能看到每条轨迹让出的交电空间及其各自最优首拍。
        self.assertEqual(result['tradeoffs']['east'],
                         dict(maximum='48', delivered='48', headroom='0', maximizer_first='-5'))
        self.assertEqual(result['tradeoffs']['west'],
                         dict(maximum='312/5', delivered='176/3', headroom='56/15',
                              maximizer_first='-10'))
        # 两条轨迹的最大交电不能拼成一张工单：各自的最优首拍不同。
        self.assertNotEqual(result['tradeoffs']['east']['maximizer_first'],
                            result['tradeoffs']['west']['maximizer_first'])

    def test_minimum_49_rejected_without_cross_subsidy(self):
        result = self.write('plan', work_order('wo-49', '49'), status=2)
        self.assertEqual(result['code'], 'YAW_PLAN_INFEASIBLE')
        self.assertFalse(result['accepted'])
        # 试算不入实绩：拍号、版本停在试算前。
        self.assertEqual(result['beat'], 0)
        self.assertEqual(result['version'], 0)
        # 东侧最大只有 48 J，西侧富余不能冲抵。
        self.assertEqual(result['maxima']['east']['energy'], '48')
        with self.open_store() as db:
            self.assertIsNone(db.db.execute(
                'SELECT 1 FROM plan_ledgers WHERE scene=?', ('wt',)).fetchone())

    def test_revision_invalidates_pending_command_and_replan_succeeds(self):
        self.write('plan', work_order('wo-42', '42'))
        self.write('observe', dict(event_id='wind-1', version=0, beat=1,
                                   observation=dict(speed='8', direction=0)))
        first = self.write('step', dict(event_id='settle-1', version=1, beat=1,
                                        observation_ref='wind-1', request='8', yaw_plan='wo-42'))
        self.assertEqual(first['frames']['yaw']['actual'], '-5')
        self.assertEqual(first['frames']['drive']['energy'], '32')
        self.assertEqual(first['plan_command'], '-5')

        recorded = self.write('observe', dict(event_id='wind-2', version=2, beat=2,
                                              observation=dict(speed='8', direction=50)))
        self.assertEqual(recorded['plan_preview'],
                         dict(status='OK', command='10', revision=1))
        revised = self.write('observe', dict(event_id='wind-2-rev', version=3, beat=2,
                                             observation=dict(speed='8', direction=305)))
        self.assertEqual(revised['plan_preview']['status'], 'YAW_PLAN_STALE')
        self.assertEqual(revised['plan_preview']['stale_command'], '10')

        # 用旧方向签出的位移结算必须被退回，拍号与已入账电量不变。
        stale = self.write('step', dict(event_id='stale-checkout', version=4, beat=2,
                                        observation_ref='wind-2', request='8',
                                        yaw_plan='wo-42'), status=2)
        self.assertEqual(stale['code'], 'YAW_PLAN_STALE')
        self.assertEqual(stale['beat'], 1)
        self.assertEqual(stale['state']['energy'], '32')

        second = self.write('step', dict(event_id='settle-2', version=4, beat=2,
                                         observation_ref='wind-2-rev', request='8',
                                         yaw_plan='wo-42', replan=True))
        self.assertEqual(second['plan_command'], '-10')
        self.assertTrue(second['plan_contingent'])
        self.assertEqual(second['frames']['yaw']['actual'], '-10')
        self.assertEqual(second['frames']['yaw']['cable']['twist'], '10')
        self.assertEqual(second['frames']['drive']['energy'], '64/3')
        self.assertEqual(second['state']['energy'], '160/3')

    def test_reopen_show_and_idempotent_resend(self):
        self.write('plan', work_order('wo-42', '42'))
        self.write('observe', dict(event_id='wind-1', version=0, beat=1,
                                   observation=dict(speed='8', direction=0)))
        first = self.write('step', dict(event_id='settle-1', version=1, beat=1,
                                        observation_ref='wind-1', request='8', yaw_plan='wo-42'))
        self.write('observe', dict(event_id='wind-2', version=2, beat=2,
                                   observation=dict(speed='8', direction=50)))
        self.write('observe', dict(event_id='wind-2-rev', version=3, beat=2,
                                   observation=dict(speed='8', direction=305)))
        second = self.write('step', dict(event_id='settle-2', version=4, beat=2,
                                         observation_ref='wind-2-rev', request='8',
                                         yaw_plan='wo-42', replan=True))
        # 关库重开后仍能查到两拍实绩与工单台账。
        with self.open_store() as db:
            shown = self.cli('joint', 'show', '--scene', 'wt')
        self.assertEqual(shown['beat'], 2)
        self.assertEqual(shown['plan']['status'], 'COMPLETE')
        self.assertEqual(shown['plan']['total'], '160/3')
        self.assertEqual([f['beat'] for f in shown['frames']['yaw']], [1, 2])
        self.assertEqual([f['actual'] for f in shown['frames']['yaw']], ['-5', '-10'])
        # 原事件重送返回原回执，不会再转一次。
        resent = self.write('step', dict(event_id='settle-2', version=4, beat=2,
                                         observation_ref='wind-2-rev', request='8',
                                         yaw_plan='wo-42', replan=True))
        self.assertEqual(resent['sequence'], second['sequence'])
        with self.open_store() as db:
            self.assertEqual(db.db.execute(
                'SELECT count(*) FROM yaw_frames WHERE scene=?', ('wt',)).fetchone()[0], 2)
        self.assertEqual(self.cli('audit')['code'], 'OK')

    def test_plan_requires_running_unlocked_joint_scene(self):
        from wind_turbine import yaw_plan as planner
        payload = planner.normalize_plan(work_order('wo', '42'))
        #  healthy RUN scene plans fine; a locked cable must be refused
        with self.open_store() as db:
            result, ledger = planner.plan(db, 'wt', payload)
        self.assertEqual(result['code'], 'OK')
        self.assertIsNotNone(ledger)
        with self.open_store() as db:
            cable = db.get('cable_states', 'wt', 'unit', 'cable')
            cable['locked'] = True
            db.put('cable_states', 'wt', 'joint', 'cable', cable)
            with self.assertRaises(Rejected) as exc:
                planner.plan(db, 'wt', payload)
        self.assertEqual(str(exc.exception), 'YAW_PLAN_NOT_ALLOWED')

    def test_input_validation(self):
        bad = work_order('bad', '42')
        bad['horizon'] = 5
        self.assertEqual(self.write('plan', bad, status=3)['code'], 'INPUT_ERROR')
        shared = work_order('bad', '42')
        shared['trajectories'][0]['weather'][0] = dict(speed='8', direction=90)
        self.assertEqual(self.write('plan', shared, status=3)['code'], 'INPUT_ERROR')
        duplicate = work_order('bad', '42')
        duplicate['trajectories'][1]['name'] = 'east'
        self.assertEqual(self.write('plan', duplicate, status=3)['code'], 'INPUT_ERROR')

    def test_completed_plan_cannot_be_referenced_again(self):
        self.write('plan', work_order('wo-42', '42'))
        self.write('observe', dict(event_id='wind-1', version=0, beat=1,
                                   observation=dict(speed='8', direction=0)))
        self.write('step', dict(event_id='settle-1', version=1, beat=1,
                                observation_ref='wind-1', request='8', yaw_plan='wo-42'))
        self.write('observe', dict(event_id='wind-2', version=2, beat=2,
                                   observation=dict(speed='8', direction=50)))
        self.write('step', dict(event_id='settle-2', version=3, beat=2,
                                observation_ref='wind-2', request='8', yaw_plan='wo-42'))
        # 工单在视野末拍已结清，再引用必须拒绝，场景退回普通追风。
        self.write('observe', dict(event_id='wind-3', version=4, beat=3,
                                   observation=dict(speed='8', direction=350)))
        rejected = self.write('step', dict(event_id='settle-3', version=5, beat=3,
                                           observation_ref='wind-3', request='8',
                                           yaw_plan='wo-42'), status=2)
        self.assertEqual(rejected['code'], 'YAW_PLAN_REFERENCE_MISMATCH')

    def test_shared_prefix_forces_one_command_three_beat_horizon(self):
        order = dict(event_id='wo3', version=0, horizon=3, trajectories=[
            dict(name='a', weather=[dict(speed='8', direction=0),
                                   dict(speed='8', direction=0),
                                   dict(speed='8', direction=50)]),
            dict(name='b', weather=[dict(speed='8', direction=0),
                                   dict(speed='8', direction=0),
                                   dict(speed='8', direction=310)])],
            options=['-10', '-5', '0', '5', '10'], request='8', minimum='0')
        result = self.write('plan', order)
        self.assertEqual(result['code'], 'OK')
        # 前两拍共用观测 -> 命令表只有 4 个节点命令（两拍共用 + 末拍两分支）。
        self.assertEqual(len(result['policy']), 4)

    def test_greedy_behavior_unchanged_without_plan(self):
        self.write('observe', dict(event_id='wind-1', version=0, beat=1,
                                   observation=dict(speed='8', direction=0)))
        first = self.write('step', dict(event_id='settle-1', version=1, beat=1,
                                        observation_ref='wind-1', request='8'))
        self.assertNotIn('plan_command', first)
        self.assertEqual(first['frames']['drive']['energy'], '32')
        # 第二拍 50° 时追风请求 +10 被扭角边界阻断并锁缆。
        self.write('observe', dict(event_id='wind-2', version=2, beat=2,
                                   observation=dict(speed='8', direction=50)))
        second = self.write('step', dict(event_id='settle-2', version=3, beat=2,
                                         observation_ref='wind-2', request='8'))
        self.assertTrue(second['frames']['yaw']['blocked'])
        self.assertEqual(second['frames']['yaw']['cable']['locked'], True)
        self.assertIn('CABLE_LOCK', second['reasons'])


if __name__ == '__main__':
    unittest.main()
