import json
from io import StringIO
from contextlib import redirect_stdout
from fractions import Fraction as F
from pathlib import Path
import tempfile
import unittest

from wind_turbine.__main__ import main
from wind_turbine import store as store_mod


def obs(speed=4, direction=0):
    return dict(speed=speed, direction=direction)


def application(min_extra='6', limit='12', support_request=8, baseline_request=4,
                slots=None, weather=(4, 4, 4)):
    return dict(
        baseline_requests=[baseline_request] * len(weather),
        support_request=support_request,
        min_extra_energy=min_extra,
        payback_requests=slots if slots is not None else [[0, 2, 4]] * (len(weather) - 1),
        payback_shortfall_limit=limit,
        weather=[obs(w) for w in weather])


class InertiaSupport(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'support.sqlite'
        self.assertEqual(self.cli('init'), {'code': 'OK', 'schema': 1})

    def cli(self, *args, status=0):
        with redirect_stdout(StringIO()) as output:
            code = main(['--db', str(self.path), *args])
        self.assertEqual(code, status, output.getvalue())
        return json.loads(output.getvalue())

    def write(self, scene, action, data, status=0):
        path = self.path.with_name('input.json')
        path.write_text(json.dumps(data))
        return self.cli('joint', action, '--scene', scene, '--input', str(path), status=status)

    def opening(self, scene, **initial):
        self.write(scene, 'create', dict(event_id='create', version=0,
                   initial=dict(history={'-1': obs(), '0': obs()}, **initial)))

    def support(self, scene, beat, version, app=None, wind=4, status=0, event=None, ref=None):
        data = dict(event_id=event or f'support-{beat}', version=version, beat=beat,
                    application=app or application())
        if ref:
            data['observation_ref'] = ref
        else:
            data['observation'] = obs(wind)
        return self.write(scene, 'support', data, status=status)

    def step(self, scene, beat, version, request, status=0, stop=False, wind=4,
             event=None, ref=None):
        data = dict(event_id=event or f'step-{beat}', version=version, beat=beat,
                    request=request, stop=stop)
        if ref:
            data['observation_ref'] = ref
        else:
            data['observation'] = obs(wind)
        return self.write(scene, 'step', data, status=status)

    def observe(self, scene, beat, version, wind):
        return self.write(scene, 'observe', dict(event_id=f'obs-{beat}', version=version,
                          beat=beat, observation=obs(wind)))

    def show(self, scene, beat=None):
        args = ('joint', 'show', '--scene', scene)
        if beat is not None:
            args += ('--beat', str(beat))
        return self.cli(*args)

    def ledger(self, scene):
        return self.show(scene)['supports'][0]

    # --- 申请退件：末速未严格低于基准时不留任何实绩 --------------------------
    def test_support_rejected_when_rotor_does_not_slow_down(self):
        self.opening('accept', speed=4)
        app = application(min_extra='1', baseline_request=4, weather=(8, 8, 8))
        rejected = self.support('accept', 1, 0, app=app, wind=8, status=2)
        self.assertEqual(rejected['code'], 'SUPPORT_SPEED_NOT_BORROWED')
        snapshot = self.show('accept')
        self.assertEqual(snapshot['supports'], [])
        self.assertEqual(snapshot['frames']['drive'], [])
        self.assertEqual(snapshot['frames']['rotor'], [])
        self.assertEqual(snapshot['beat'], 0)
        # 试算帧不得混入正式实绩
        with store_mod.Store(self.path) as db:
            self.assertEqual(db.db.execute(
                'SELECT count(*) FROM support_states').fetchone()[0], 0)
            self.assertEqual(db.db.execute(
                'SELECT count(*) FROM supports').fetchone()[0], 0)
        self.assertEqual(self.cli('audit')['code'], 'OK')

    def test_support_beat_must_deliver_the_minimum_extra_energy(self):
        self.opening('shortfall')
        app = application(min_extra='7')  # 实际多交只有 6 J
        rejected = self.support('shortfall', 1, 0, app=app, status=2)
        self.assertEqual(rejected['code'], 'SUPPORT_ENERGY_NOT_DELIVERED')
        self.assertEqual(self.show('shortfall')['supports'], [])

    def test_application_without_completable_plan_is_refused(self):
        self.opening('noplan')
        # 只允许高转矩档：转速余量到末拍都回不到基准（参见两拍均取 4 的枚举）
        app = application(slots=[[4], [4]], weather=(4, 4, 4))
        rejected = self.support('noplan', 1, 0, app=app, status=2)
        self.assertEqual(rejected['code'], 'SUPPORT_NO_COMPLETABLE_PLAN')
        self.assertEqual(self.show('noplan')['beat'], 0)

    # --- 默认取舍：优先最早恢复调用资格 ---------------------------------------
    def test_default_policy_recovers_eligibility_at_earliest_beat(self):
        self.opening('early')
        accepted = self.support('early', 1, 0)
        block = accepted['support']
        self.assertEqual(block['status'], 'OPEN')
        self.assertEqual(block['actual'], dict(energy='16', speed='2'))
        self.assertEqual(block['baseline'], dict(energy='10', speed='5/2'))
        self.assertEqual(block['extra_energy'], '6')
        self.assertEqual(block['plan'],
                         dict(requests=['0'], gaps=['12'], settle_beat=2, max_gap='12'))
        self.assertEqual(block['eligible_beat'], 3)
        # 第二拍请求 0，少交 12 J，拍末转速 3 达到基准 3，当拍结清
        beat2 = self.step('early', 2, 1, 0)
        drive2 = beat2['frames']['drive']
        self.assertEqual((drive2['energy'], drive2['speed']), ('0', '3'))
        self.assertEqual(beat2['support']['status'], 'SETTLED')
        self.assertEqual(beat2['support']['settled_beat'], 2)
        # 第三拍就是普通办理，不再受支援约束
        beat3 = self.step('early', 3, 2, 4)
        self.assertNotIn('support', beat3)
        self.assertEqual(beat3['frames']['drive']['energy'], '14')
        snapshot = self.show('early')
        self.assertTrue(snapshot['support_available'])
        ledger = snapshot['supports'][0]
        self.assertEqual(ledger['status'], 'SETTLED')
        self.assertEqual(ledger['eligible_beat'], 3)
        baseline = [(e['beat'], e['frames']['drive']['energy'], e['frames']['drive']['speed'])
                    for e in ledger['tracks']['baseline']]
        actual = [(e['beat'], e['frames']['drive']['energy'], e['frames']['drive']['speed'])
                  for e in ledger['tracks']['actual']]
        self.assertEqual(baseline, [(1, '10', '5/2'), (2, '12', '3')])
        self.assertEqual(actual, [(1, '16', '2'), (2, '0', '3')])
        # 正式实绩帧里只有实办轨迹；基准只存在支援账里
        self.assertEqual([f['energy'] for f in snapshot['frames']['drive']], ['16', '0', '14'])
        self.cli('audit')

    def test_operator_may_choose_lower_gap_plan_with_later_recovery(self):
        self.opening('slow')
        self.support('slow', 1, 0)
        beat2 = self.step('slow', 2, 1, 2)
        self.assertEqual(beat2['support']['status'], 'OPEN')
        self.assertEqual(beat2['frames']['drive']['energy'], '11/2')
        # 第三拍之前来的下一笔申请必须退回
        rejected = self.support('slow', 3, 2, status=2)
        self.assertEqual(rejected['code'], 'SUPPORT_ALREADY_OPEN')
        beat3 = self.step('slow', 3, 2, 2)
        self.assertEqual(beat3['support']['status'], 'SETTLED')
        self.assertEqual(beat3['support']['settled_beat'], 3)
        self.assertEqual(beat3['frames']['drive']['energy'], '7')
        ledger = self.ledger('slow')
        # 逐拍交付账：支援拍多交 6 J（负缺口），随后两拍缺口 13/2 与 7
        self.assertEqual([(d['beat'], d['request'], d['gap']) for d in ledger['delivered']],
                         [(1, '8', '-6'), (2, '2', '13/2'), (3, '2', '7')])
        self.assertEqual(ledger['plan']['settle_beat'], 3)
        # 回补期间（不含支援拍）的单拍最大缺口
        payback_gaps = [F(d['gap']) for d in ledger['delivered'][1:]]
        self.assertEqual(str(max(payback_gaps)), '7')
        # 各回补拍实际采用的转矩档
        self.assertEqual([d['request'] for d in ledger['delivered'][1:]], ['2', '2'])
        # 同一张申请
        self.assertEqual(ledger['support_event'], 'support-1')

    # --- 少交上限收紧到 8 J ----------------------------------------------------
    def test_tight_shortfall_limit_keeps_only_completable_arrangement(self):
        self.opening('tight')
        accepted = self.support('tight', 1, 0, app=application(limit='8'))
        self.assertEqual(accepted['support']['plan'],
                         dict(requests=['2', '2'], gaps=['13/2', '7'],
                              settle_beat=3, max_gap='7'))
        self.step('tight', 2, 1, 2)
        beat3 = self.step('tight', 3, 2, 2)
        self.assertEqual(beat3['support']['status'], 'SETTLED')

    def test_greedy_request_then_infeasible_tail_is_rejected_but_loan_survives(self):
        self.opening('greedy')
        self.support('greedy', 1, 0, app=application(limit='8'))
        self.step('greedy', 2, 1, 2)  # 保持 OPEN，当拍缺口 13/2
        # 第三拍只顾恢复而请求 0：基准交 14 J、实办交 0 J，缺口 14 J 超过 8 J 上限
        rejected = self.step('greedy', 3, 2, 0, status=2)
        self.assertEqual(rejected['code'], 'PAYBACK_SHORTFALL_EXCEEDED')
        # 拒绝不推进拍号，已入账的支援仍在
        self.assertEqual(self.show('greedy')['beat'], 2)
        ledger = self.ledger('greedy')
        self.assertEqual(ledger['status'], 'OPEN')
        self.assertEqual([e['frames']['drive']['energy']
                          for e in ledger['tracks']['actual']], ['16', '11/2'])
        # 换可行请求后仍能结清（拒绝不耗版本号）
        beat3 = self.step('greedy', 3, 2, 2, event='step-3-retry')
        self.assertEqual(beat3['support']['status'], 'SETTLED')

    def test_choice_without_any_completable_tail_defaults_at_once(self):
        self.opening('deadend')
        self.support('deadend', 1, 0, app=application(limit='8'))
        # 第二拍请求 4：转速恢复得太慢，窗口内再也追不上基准
        result = self.step('deadend', 2, 1, 4)
        self.assertEqual(result['support']['status'], 'DEFAULTED')
        self.assertEqual(result['support']['default_reason'], 'NO_COMPLETABLE_ARRANGEMENT')
        ledger = self.ledger('deadend')
        # 未履约拍不写入支援轨迹；支援拍借出的 16 J 仍保留可查
        self.assertEqual([e['frames']['drive']['energy']
                          for e in ledger['tracks']['actual']], ['16'])
        # 该拍的实办实绩仍按普通联合帧入账
        self.assertEqual(self.show('deadend')['frames']['drive'][1]['energy'], '10')
        # 交回普通办理
        self.assertNotIn('support', self.step('deadend', 3, 2, 4))

    def test_request_outside_payback_options_is_refused(self):
        self.opening('options')
        self.support('options', 1, 0, app=application(slots=[[0, 2], [0, 2, 4]]))
        rejected = self.step('options', 2, 1, 4, status=2)
        self.assertEqual(rejected['code'], 'REQUEST_NOT_IN_PAYBACK_OPTIONS')

    # --- 补录风况后用同一份新观测重排 ------------------------------------------
    def test_revised_observation_replans_remaining_payback(self):
        self.opening('revised')
        self.support('revised', 1, 0, app=application(limit='8'))
        # 关库重开后再补录
        with store_mod.Store(self.path) as reopened:
            reopened.check()
        self.observe('revised', 2, 1, 12)
        beat2 = self.step('revised', 2, 2, 2, ref='obs-2')
        self.assertEqual(beat2['frames']['drive']['energy'], '41/6')
        self.assertEqual(beat2['support']['gap'], '47/6')
        self.assertEqual(beat2['support']['status'], 'OPEN')
        beat3 = self.step('revised', 3, 3, 4)
        self.assertEqual(beat3['frames']['drive']['energy'], '16')
        self.assertEqual(beat3['support']['status'], 'SETTLED')
        ledger = self.ledger('revised')
        self.assertEqual([e['frames']['drive']['energy']
                          for e in ledger['tracks']['baseline']], ['10', '44/3', '16'])
        self.assertEqual([e['frames']['drive']['energy']
                          for e in ledger['tracks']['actual']], ['16', '41/6', '16'])
        # 首拍 16 J 支援实绩与新风窗结清都可核对
        self.assertEqual(self.show('revised', beat=1)['frames']['drive'][0]['energy'], '16')
        self.assertEqual(self.cli('audit')['code'], 'OK')

    def test_revision_without_viable_arrangement_defaults_the_loan(self):
        self.opening('badwind')
        self.support('badwind', 1, 0, app=application(limit='8'))
        # 第二拍无风（缺测）：风窗缺口会制动，任何安排都走不完
        self.observe('badwind', 2, 1, None) if False else self.write(
            'badwind', 'observe', dict(event_id='obs-2', version=1, beat=2,
                                       observation={'missing': True}))
        result = self.step('badwind', 2, 2, 2, ref='obs-2', status=0)
        self.assertEqual(result['support']['status'], 'DEFAULTED')
        ledger = self.ledger('badwind')
        self.assertEqual(ledger['defaulted_beat'], 2)
        self.assertEqual(ledger['default_reason'], 'NO_COMPLETABLE_ARRANGEMENT')
        # 原始实绩保留：支援拍 16 J 仍可查
        self.assertEqual([e['frames']['drive']['energy']
                          for e in ledger['tracks']['actual']], ['16'])
        # 交回普通办理（未履约事件已经推进了拍号与版本）
        ordinary = self.step('badwind', 3, 3, 4)
        self.assertNotIn('support', ordinary)
        self.assertTrue(self.show('badwind')['support_available'])

    # --- 操作员停车：记未履约，实绩保留，普通步进不能绕开回补 ------------------
    def test_operator_stop_defaults_support_but_keeps_loan_energy(self):
        self.opening('stop')
        self.support('stop', 1, 0)
        stopped = self.step('stop', 2, 1, 4, stop=True)
        self.assertEqual(stopped['reasons'], ['OPERATOR_STOP'])
        self.assertEqual(stopped['frames']['drive']['energy'], '0')
        self.assertEqual(stopped['support']['status'], 'DEFAULTED')
        ledger = self.ledger('stop')
        self.assertEqual(ledger['status'], 'DEFAULTED')
        self.assertEqual(ledger['default_reason'], 'OPERATOR_STOP')
        self.assertEqual([e['frames']['drive']['energy']
                          for e in ledger['tracks']['actual']], ['16'])
        # 普通步进不能在支援未结清时绕开：停车拍本身已经按回补拍入账并结清该笔账
        self.assertTrue(self.show('stop')['support_available'])

    def test_ordinary_step_and_service_cannot_bypass_open_payback(self):
        self.opening('guard')
        self.support('guard', 1, 0)
        # 服务事件被挡
        blocked = self.write('guard', 'service', dict(
            event_id='fault', version=1, component='pump', operation='fault'), status=2)
        self.assertEqual(blocked['code'], 'SUPPORT_STILL_OPEN')
        # 回补拍的请求档位仍受单上约束，不能借普通步进任意请求
        blocked = self.step('guard', 2, 1, 6, status=2)
        self.assertEqual(blocked['code'], 'REQUEST_NOT_IN_PAYBACK_OPTIONS')
        self.assertEqual(self.show('guard')['beat'], 1)

    # --- 受理资格与查询 ---------------------------------------------------------
    def test_only_running_joint_scene_may_apply(self):
        self.opening('braked', mode='BRAKED', pitches=[30, 30, 30])
        rejected = self.support('braked', 1, 0, status=2)
        self.assertEqual(rejected['code'], 'SUPPORT_REQUIRES_RUNNING')

    def test_one_open_support_per_machine(self):
        self.opening('one')
        self.support('one', 1, 0)
        rejected = self.support('one', 2, 1, status=2)
        self.assertEqual(rejected['code'], 'SUPPORT_ALREADY_OPEN')

    def test_settled_support_allows_the_next_application(self):
        self.opening('next')
        self.support('next', 1, 0)
        self.step('next', 2, 1, 0)  # 第二拍结清
        # 从结清后的状态重新申请：两拍回补窗口内能走完
        app = application(min_extra='1', limit='12', weather=(4, 4, 4))
        accepted = self.support('next', 3, 2, app=app, status=0)
        self.assertEqual(accepted['code'], 'OK')
        self.assertEqual(accepted['support']['support_event'], 'support-3')
        snapshot = self.show('next')
        self.assertEqual([s['status'] for s in snapshot['supports']], ['SETTLED', 'OPEN'])

    def test_show_beat_filter_keeps_ledger_queries_consistent(self):
        self.opening('filter')
        self.support('filter', 1, 0, app=application(limit='8'))
        self.step('filter', 2, 1, 2)
        first = self.show('filter', beat=1)
        self.assertEqual(first['supports'][0]['tracks']['actual'][0]['beat'], 1)
        self.assertEqual(first['supports'][0]['tracks']['baseline'][0]['beat'], 1)
        self.assertEqual(len(first['supports'][0]['tracks']['actual']), 1)

    def test_input_validation_for_support_application(self):
        self.opening('input')
        bad = dict(baseline_requests=[4], support_request=8, min_extra_energy=6,
                   payback_requests=[[0, 2, 4]], payback_shortfall_limit=12,
                   weather=[obs(), obs()])  # 长度不一致
        rejected = self.write('input', 'support',
                              dict(event_id='bad', version=0, beat=1, application=bad), status=3)
        self.assertEqual(rejected['code'], 'INPUT_ERROR')
        bad2 = application()
        bad2['payback_requests'] = [[9]]  # 超出转矩域
        rejected = self.write('input', 'support',
                              dict(event_id='bad2', version=0, beat=1,
                                   application=bad2, observation=obs()), status=3)
        self.assertEqual(rejected['code'], 'INPUT_ERROR')
        bad3 = application()
        bad3['weather'] = [obs(26)]  # 风速越界
        rejected = self.write('input', 'support',
                              dict(event_id='bad3', version=0, beat=1,
                                   application=bad3, observation=obs()), status=3)
        self.assertEqual(rejected['code'], 'INPUT_ERROR')

    def test_payback_window_longer_than_four_beats_is_refused(self):
        self.opening('long')
        app = application(weather=(4, 4, 4, 4, 4, 4))
        rejected = self.support('long', 1, 0, app=app, status=2)
        self.assertEqual(rejected['code'], 'PAYBACK_WINDOW_TOO_LONG')

    def test_observation_reference_mismatch_on_support_beat(self):
        self.opening('ref')
        self.observe('ref', 1, 0, 4)
        rejected = self.support('ref', 1, 1, ref='unknown-event', status=2,
                                event='support-bad-ref')
        self.assertEqual(rejected['code'], 'OBSERVATION_REFERENCE_MISMATCH')
        accepted = self.support('ref', 1, 1, ref='obs-1', event='support-good-ref')
        self.assertEqual(accepted['code'], 'OK')

    def test_support_event_is_idempotent_and_conflict_safe(self):
        self.opening('idem')
        app = application()
        first = self.support('idem', 1, 0, app=app)
        again = self.support('idem', 1, 0, app=app)
        self.assertEqual(first, again)
        changed = dict(app, min_extra_energy='1')
        conflict = self.support('idem', 1, 0, app=changed, status=2)
        self.assertEqual(conflict['code'], 'EVENT_CONFLICT')

    def test_unassisted_scene_keeps_original_joint_handling(self):
        self.opening('plain')
        result = self.step('plain', 1, 0, 4)
        self.assertEqual(result['code'], 'OK')
        self.assertNotIn('support', result)
        snapshot = self.show('plain')
        self.assertEqual(snapshot['supports'], [])
        self.assertTrue(snapshot['support_available'])
        self.assertEqual(snapshot['frames']['drive'][0]['energy'], '10')


if __name__ == '__main__':
    unittest.main()
