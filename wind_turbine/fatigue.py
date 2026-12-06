"""轴系疲劳查询与试拍办理（合成载荷指标，四点雨流记账）。

载荷点约定（每个已结算的联合拍一个有符号点）::

    load = 转子实绩气动转矩 rotor_frames.aero
           - 传动实绩实际发电转矩 drive_frames.torque
           - 传动实绩实际制动转矩 drive_frames.brake_torque

两个实绩按同一 ``scene`` + 同一 ``beat`` 配对，直接读 SQLite 中已经落账的
``rotor_frames`` / ``drive_frames``，因此关库重开、老场景都能回查。请求转矩、
观测补录、维修、重送回执都不产生载荷点；制动拍即使交电为零，制动转矩仍使该拍
载荷为负，序列中照常保留。

记账采用教员指定的四点雨流法：

1. 按拍取载荷，连续相等值合并，单调段只留端点，得到转折点序列；
2. 四个连续转折点中，若中间一段幅值不大于两侧各自幅值，中间一段计一个整循环
   （损伤记幅值平方），移除中间两点后对缩短后的序列继续检查；
3. 最终仍留在首尾之间的相邻转折各按半循环记账（损伤记幅值平方的一半）。

查询始终返回精确有理数损伤。试拍核签提供两种办法：

- ``exact``（实际入口默认采用，裁决依据）：把试拍将产生的载荷接在已结算序列后，
  对整段重跑四点雨流，以 ``已闭合损伤 + 当前半循环折算量`` 与教员给出的累计
  损伤上限比较，``<=`` 才办理（等于上限可办）。核算是精确的，且旧的未闭合半循环
  在新拍加入后会重新参与闭合，不会被提前封账。
- ``bound``（保守上界筛查，供复核员重算安全证据）：上界取
  ``整段最大载荷跨度 × 转折序列总变差 / 2``。上界 ``<=`` 上限才办理；上界超过
  上限时只“暂缓并给出上界”，不声称精确损伤已证实超限。

核定（dry-run，不写任何实绩）与过账（走原 ``joint step`` 入口）针对同一份当前
场景状态和同一笔输入；过账时 ``joint.apply`` 在写事务内复核场景版本、拍号与事件
标识，期间若有中间报送改变版本，旧输入只会得到 ``VERSION_CONFLICT``，不会拿旧
结果过账，也不会推进拍号或留下试算实绩。
"""

import json
import re
from contextlib import contextmanager
from fractions import Fraction as F

from . import joint
from .exact import InputError, Rejected
from .inputs import normalize

EXACT = 'exact'
BOUND = 'bound'
METHODS = (EXACT, BOUND)

#: 实际试拍入口采用的核签办法及其裁决依据（验收要求选定一种并注明）。
DEFAULT_METHOD = EXACT
ADJUDICATION_BASIS = {
    EXACT: ('精确四点雨流核签：试拍载荷接入完整已结算序列后整体重算，'
            '以 closed_damage + half_damage 的精确有理数折算与累计损伤上限比较，'
            '小于等于上限即办理。该办法与查询口径完全一致，旧半循环可继续闭合。'),
    BOUND: ('保守上界核签：以“整段最大载荷跨度 × 转折序列总变差 / 2”作为可由'
            '复核员直接重算的安全上界，上界小于等于上限才办理。上界超限仅触发暂缓，'
            '不等于精确损伤证实超限；任何查询仍报告精确损伤。'),
}

_CAP_RE = re.compile(r'[+-]?(?:\d+(?:\.\d+)?|\d+/\d+)')


def as_fraction(value):
    """把帧里的整数、约分字符串或 Fraction 统一成精确 Fraction。"""
    if isinstance(value, F):
        return value
    return F(str(value))


def parse_cap(cap):
    """累计损伤上限接受 int/Fraction 或精确数值字符串（整数、十进制、分数字符串）。"""
    if isinstance(cap, F):
        return cap
    if type(cap) is int:
        return F(cap)
    if isinstance(cap, str) and _CAP_RE.fullmatch(cap.strip()):
        try:
            return F(cap.strip())
        except ValueError as exc:
            raise InputError(f'invalid damage cap {cap!r}') from exc
    raise InputError(f'invalid damage cap {cap!r}')


def load_point(rotor_frame, drive_frame):
    """同一结算拍的一对实绩 -> 有符号轴系载荷点。"""
    return (as_fraction(rotor_frame['aero'])
            - as_fraction(drive_frame['torque'])
            - as_fraction(drive_frame['brake_torque']))


def load_series(store, scene):
    """按 scene+beat 配对已落账的转子/传动实绩，返回按拍排序的载荷点。

    只读取不可变实绩帧；观测补录、维修和回执本身不产生点。返回的每个点带齐
    三个实绩分量，便于复核载荷公式。
    """
    rotor = {row['beat']: json.loads(row['data']) for row in store.db.execute(
        'SELECT beat,data FROM rotor_frames WHERE scene=? ORDER BY beat', (scene,))}
    drive = {row['beat']: json.loads(row['data']) for row in store.db.execute(
        'SELECT beat,data FROM drive_frames WHERE scene=? ORDER BY beat', (scene,))}
    points = []
    for beat in sorted(set(rotor) & set(drive)):
        rf, df = rotor[beat], drive[beat]
        points.append(dict(
            beat=beat,
            load=load_point(rf, df),
            rotor_aero=as_fraction(rf['aero']),
            drive_torque=as_fraction(df['torque']),
            brake_torque=as_fraction(df['brake_torque']),
            event_id=rf.get('event_id'),
            rotor_code=rf.get('code'),
            drive_braking=df.get('braking'),
        ))
    unpaired = sorted((set(rotor) ^ set(drive)))
    return points, unpaired


def turning_points(values):
    """按拍取转折点：连续相等值合并；单调段只保留首尾端点。"""
    merged = []
    for value in values:
        point = as_fraction(value)
        if not merged or merged[-1] != point:
            merged.append(point)
    if len(merged) <= 2:
        return merged
    turns = [merged[0]]
    for i in range(1, len(merged) - 1):
        previous, current, following = merged[i - 1], merged[i], merged[i + 1]
        # 严格转向（合并相等值后相邻差非零，乘积 < 0 即局部峰/谷）。
        if (current - previous) * (following - current) < 0:
            turns.append(current)
    turns.append(merged[-1])
    return turns


def rainflow(turns):
    """四点雨流归约。

    返回已闭合整循环（幅值列表与损伤）、归约后残余转折、残余相邻半循环
    （幅值列表与损伤）以及精确损伤合计。
    """
    residual = list(turns)
    closed_ranges = []
    while True:
        for i in range(len(residual) - 3):
            left = abs(residual[i + 1] - residual[i])
            middle = abs(residual[i + 2] - residual[i + 1])
            right = abs(residual[i + 3] - residual[i + 2])
            if middle <= left and middle <= right:
                # 中间一段闭合为整循环，移除中间两点后对缩短序列重新检查。
                closed_ranges.append(middle)
                del residual[i + 1:i + 3]
                break
        else:
            break
    half_ranges = [abs(residual[i + 1] - residual[i]) for i in range(len(residual) - 1)]
    closed_damage = sum((amplitude * amplitude for amplitude in closed_ranges), F(0))
    half_damage = sum((amplitude * amplitude for amplitude in half_ranges), F(0)) / 2
    return dict(
        closed_ranges=closed_ranges,
        residual=residual,
        half_ranges=half_ranges,
        closed_damage=closed_damage,
        half_damage=half_damage,
        total_damage=closed_damage + half_damage,
    )


def conservative_bound(values, turns=None):
    """保守上界 = 整段最大载荷跨度 × 转折序列总变差 / 2。"""
    values = [as_fraction(value) for value in values]
    if not values:
        return F(0)
    if turns is None:
        turns = turning_points(values)
    span = max(values) - min(values)
    variation = sum((abs(turns[i + 1] - turns[i]) for i in range(len(turns) - 1)), F(0))
    return span * variation / 2


def damage_report(values):
    """对一条完整载荷序列计算转折点、雨流损伤与保守上界。"""
    turns = turning_points(values)
    counts = rainflow(turns)
    bound = conservative_bound(values, turns)
    closed_cycles = [dict(range=amplitude, damage=amplitude * amplitude)
                    for amplitude in counts['closed_ranges']]
    half_cycles = [dict(range=amplitude, damage=amplitude * amplitude / 2)
                   for amplitude in counts['half_ranges']]
    return dict(turning_points=turns, closed_cycles=closed_cycles, half_cycles=half_cycles,
                closed_damage=counts['closed_damage'], half_damage=counts['half_damage'],
                total_damage=counts['total_damage'], upper_bound=bound,
                residual=counts['residual'])


def query(store, scene):
    """查询联合场景截至当前已结算序列的精确疲劳账。

    只读；返回的损伤均为 Fraction，CLI/JSON 输出经 ``exact.encode`` 变为约分字符串。
    """
    store.check()
    row = store.scene(scene)
    if row is None:
        raise Rejected('SCENE_NOT_FOUND')
    points, unpaired = load_series(store, scene)
    report = damage_report([point['load'] for point in points])
    return dict(
        code='OK',
        scene=scene,
        source=row['source'],
        beat=row['beat'],
        version=row['version'],
        points=points,
        unpaired_beats=unpaired,
        **report,
    )


class _DryRunStore:
    """核定用只读穿透存储。

    读操作委托真实 ``Store``；``put`` 全部丢弃（试算不得留下实绩/状态落账）；
    试算输入若带内联观测，``observe`` 只在本对象内缓冲，使随后的风窗读取能看到
    该观测，但真实 ``wind_observations`` 不被写入。这样 ``joint.step`` 与正式
    过账走的是同一段生产计算，试拍载荷与过账实绩必然一致。
    """

    def __init__(self, store):
        self._store = store
        self._observations = {}

    def __getattr__(self, name):
        return getattr(self._store, name)

    def put(self, table, scene, source, key, value):
        return None

    def observation(self, scene, beat):
        pending = self._observations.get(beat)
        if pending:
            revision, event, data = pending[-1]
            return dict(data, beat=beat, revision=revision, event_id=event, source='joint')
        return self._store.observation(scene, beat)

    def observe(self, scene, source, beat, event, data):
        current = self.observation(scene, beat)
        revision = current.get('revision', 0) + 1
        self._observations.setdefault(beat, []).append((revision, event, data))
        return self.observation(scene, beat)

    @contextmanager
    def transaction(self, write=True):
        yield self


def evaluate_data(store, scene, data, cap, method=DEFAULT_METHOD):
    """对一笔已规范化的 step 输入做核定（不写库）。

    返回核定报告；场景不存在或试算本身被业务规则拒绝时返回带 ``code`` 的
    不可办理结果，调用方不得过账。
    """
    if method not in METHODS:
        raise InputError(f'unknown fatigue method {method!r}')
    cap_value = parse_cap(cap)
    row = store.scene(scene)
    if row is None:
        return dict(code='SCENE_NOT_FOUND', accepted=False, posted=False, scene=scene,
                    method=method, cap=cap_value)
    points, unpaired = load_series(store, scene)
    existing = [point['load'] for point in points]

    # 用当前场景状态的新鲜副本跑真实 step；dry store 吞掉所有写入。
    state = json.loads(row['state'])
    dry = _DryRunStore(store)
    try:
        outcome, _incident = joint.step(dry, row, state, data, False)
    except Rejected as exc:
        return dict(code=str(exc), accepted=False, posted=False, scene=scene,
                    event_id=data.get('event_id'), method=method, cap=cap_value,
                    stage='assessment', scene_version=row['version'],
                    current_beat=row['beat'])

    frames = outcome.get('frames', {})
    if 'rotor' not in frames or 'drive' not in frames:
        return dict(code='TRIAL_EVIDENCE_INSUFFICIENT', accepted=False, posted=False,
                    scene=scene, event_id=data.get('event_id'), method=method, cap=cap_value,
                    stage='assessment', scene_version=row['version'], current_beat=row['beat'],
                    unpaired_beats=unpaired)

    prospective = load_point(frames['rotor'], frames['drive'])
    candidate = existing + [prospective]
    report = damage_report(candidate)

    version_match = data.get('version') == row['version']
    beat_match = data.get('beat') == row['beat'] + 1
    if method == EXACT:
        approved = report['total_damage'] <= cap_value
        decision = 'APPROVE' if approved else 'REJECT_LIMIT'
        gate_value = report['total_damage']
    else:
        approved = report['upper_bound'] <= cap_value
        decision = 'APPROVE' if approved else 'HOLD_BOUND'
        gate_value = report['upper_bound']

    return dict(
        code='OK',
        approved=approved,
        posted=False,
        scene=scene,
        event_id=data.get('event_id'),
        method=method,
        adjudication_basis=ADJUDICATION_BASIS[method],
        cap=cap_value,
        gate_value=gate_value,
        decision=decision,
        scene_version=row['version'],
        input_version=data.get('version'),
        version_match=version_match,
        current_beat=row['beat'],
        target_beat=data.get('beat'),
        beat_match=beat_match,
        existing_points=existing,
        prospective_load=prospective,
        prospective_components=dict(
            rotor_aero=as_fraction(frames['rotor']['aero']),
            drive_torque=as_fraction(frames['drive']['torque']),
            brake_torque=as_fraction(frames['drive']['brake_torque'])),
        sequence=candidate,
        unpaired_beats=unpaired,
        dry_code=outcome.get('code'),
        dry_reasons=outcome.get('reasons', []),
        # 两种核签办法下都必须报告的精确损伤（Fraction）。
        exact_closed_damage=report['closed_damage'],
        exact_half_damage=report['half_damage'],
        exact_total=report['total_damage'],
        **report,
    )


def assess(store, scene, raw, cap, method=DEFAULT_METHOD):
    """核定入口：接收与 ``joint step`` 同形的原始输入（含 event_id/version）。"""
    data = normalize('step', raw, 'joint')
    return evaluate_data(store, scene, data, cap, method)


def post_step(store, scene, data):
    """过账：走原联合 step 入口（接收已规范化数据），版本/拍号/事件标识在事务内复核。"""
    return joint.apply(store, scene, 'step', data, 'joint')


def _replay_if_recorded(store, scene, data, cap_value, method):
    """同一事件标识已有回执时，按平台事件语义取回原回执（含 EVENT_CONFLICT）。

    已成功办理的试拍按原事件重送必须取回原实绩；此时不再用推进后的状态重新
    核定，也不会重复推进拍号。载荷查询仍实时读库，损伤口径始终是精确雨流。
    """
    event = data.get('event_id')
    if not event or store.db.execute(
            'SELECT 1 FROM receipts WHERE scene=? AND event=?', (scene, event)).fetchone() is None:
        return None
    receipt = post_step(store, scene, data)
    fatigue_report = query(store, scene) if receipt.get('accepted') else None
    return dict(
        code=receipt.get('code'),
        accepted=bool(receipt.get('accepted')),
        posted=bool(receipt.get('accepted')),
        replayed=True,
        scene=scene,
        event_id=event,
        method=method,
        cap=cap_value,
        receipt=receipt,
        fatigue=fatigue_report,
    )


def trial(store, scene, data, cap, method=DEFAULT_METHOD):
    """试拍办理（已规范化输入）：核定通过才过账；否则不推进拍号、不留试算实绩。"""
    if method not in METHODS:
        raise InputError(f'unknown fatigue method {method!r}')
    cap_value = parse_cap(cap)
    replayed = _replay_if_recorded(store, scene, data, cap_value, method)
    if replayed is not None:
        return replayed
    assessment = evaluate_data(store, scene, data, cap_value, method)
    return _finish(store, scene, data, assessment, method)


def trial_submit(store, scene, raw, cap, method=DEFAULT_METHOD):
    """试拍入口：接收通常可由 ``joint step`` 办理的原始待结算输入与累计损伤上限。

    选定的实际入口办法默认为 ``exact``（精确四点雨流核签），裁决依据见
    :data:`ADJUDICATION_BASIS`；``method='bound'`` 可改用保守上界筛查。
    """
    data = normalize('step', raw, 'joint')
    return trial(store, scene, data, cap, method)


def _finish(store, scene, data, assessment, method):
    if assessment.get('code') != 'OK':
        # 场景缺失、试算被业务规则拒绝或证据不足：直接返回，绝不过账。
        return assessment
    if not assessment['approved']:
        if method == EXACT:
            code = 'TRIAL_DAMAGE_LIMIT'
        else:
            # 保守上界超限是“暂缓”，不是已证实的精确超限。
            code = 'TRIAL_BOUND_HOLD'
        return dict(assessment, accepted=False, posted=False, code=code)

    # 核定与过账针对同一笔输入；过账重新读取当前场景行并原子复核版本。
    receipt = post_step(store, scene, data)
    fatigue = query(store, scene) if receipt.get('accepted') else None
    return dict(
        code=receipt.get('code'),
        accepted=bool(receipt.get('accepted')),
        posted=bool(receipt.get('accepted')),
        scene=scene,
        event_id=data.get('event_id'),
        method=method,
        cap=assessment['cap'],
        decision=assessment['decision'],
        adjudication_basis=assessment['adjudication_basis'],
        prospective_load=assessment['prospective_load'],
        exact_closed_damage=assessment['closed_damage'],
        exact_half_damage=assessment['half_damage'],
        exact_total=assessment['total_damage'],
        upper_bound=assessment['upper_bound'],
        version_match=assessment['version_match'],
        assessment=assessment,
        receipt=receipt,
        fatigue=fatigue,
    )


# -- 业务语言别名与便捷入口（不改变上述契约） -----------------------------

def load_points(store, scene):
    """只取按拍排序的有符号载荷点（Fraction 列表）。"""
    points, _unpaired = load_series(store, scene)
    return [point['load'] for point in points]


def count_damage(values):
    """对一条按拍载荷序列一次性完成转折点提取与四点雨流记账。"""
    return damage_report(list(values))


fatigue_query = query
query_fatigue = query
rainflow_count = rainflow
trial_step = trial_submit
