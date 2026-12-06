"""偏航试算与工单指令有效性判断。

试算从联合场景自己的冻结规则与当前状态起算，沿每条命名风况轨迹接续风窗、
桨距、扭角、轴速与温度，不写入任何实绩帧。指令必须满足非预期性约束：两条
轨迹在当拍之前看到的风速、风向完全一致时，当拍位移必须相同。

推荐依据固定为最大最小（maximin）准则：在所有可执行安排中，先最大化各轨迹
累计交电的最小值，再按各轨迹交电降序字典序、首拍位移绝对值与数值稳定
打破平局。被推荐的安排不会被另一套安排在所有轨迹上追平且在某一条上超过。
"""
import json
from fractions import Fraction as F

from . import drive, rotor, yaw
from .exact import InputError, Rejected, encode, number
from .inputs import fields, identity, integer

LEDGER_TABLE = 'plan_ledgers'
PLAN_BEAT_LIMIT = 4
PLAN_BEAT_FLOOR = 2


def _fraction(value, lo=None, hi=None):
    if isinstance(value, F):
        converted = value
    else:
        converted = F(number(value, lo if lo is not None else -10**9,
                             hi if hi is not None else 10**9))
    if lo is not None and not lo <= converted <= hi:
        raise InputError('number outside domain')
    return converted


def normalize_plan(data):
    if not isinstance(data, dict):
        raise InputError('plan payload must be an object')
    fields(data, ('event_id', 'version', 'horizon', 'trajectories', 'options', 'request', 'minimum'))
    result = dict(event_id=identity(data['event_id']), version=integer(data['version']),
                  horizon=integer(data['horizon'], 1))
    if not PLAN_BEAT_FLOOR <= result['horizon'] <= PLAN_BEAT_LIMIT:
        raise InputError('horizon must be between 2 and 4 beats')
    options = data['options']
    if not isinstance(options, list) or not options or len(options) != len(set(map(str, options))):
        raise InputError('options must be a non-empty list without duplicates')
    result['options'] = [_fraction(v, -10, 10) for v in options]
    result['request'] = _fraction(data['request'], 0, 8)
    result['minimum'] = _fraction(data['minimum'], 0, 10**9)
    trajectories = data['trajectories']
    if not isinstance(trajectories, list) or len(trajectories) < 2:
        raise InputError('at least two named trajectories are required')
    names = set()
    normalized = []
    for item in trajectories:
        fields(item, ('name', 'weather'))
        name = identity(item['name'])
        if name in names:
            raise InputError('duplicate trajectory name')
        names.add(name)
        weather = item['weather']
        if not isinstance(weather, list) or len(weather) != result['horizon']:
            raise InputError('each trajectory must carry one weather entry per planned beat')
        normalized.append(dict(name=name, weather=[_weather(w) for w in weather]))
    root = signature(normalized[0]['weather'][0])
    if any(signature(t['weather'][0]) != root for t in normalized):
        raise InputError('all trajectories must share the first-beat observation')
    result['trajectories'] = normalized
    return result


def _direction(value):
    converted = _fraction(value, 0, 360)
    if converted == 360:
        raise InputError('direction must be in [0,360)')
    return converted


def _weather(item):
    if not isinstance(item, dict):
        raise InputError('weather entry must be an object')
    if item.get('missing') is True:
        if item != {'missing': True}:
            raise InputError('missing weather carries no speed or direction')
        return dict(missing=True)
    fields(item, ('speed', 'direction'), ('missing',))
    if item.get('missing', False) is not False:
        raise InputError('invalid missing flag')
    return dict(missing=False, speed=_fraction(item['speed'], 0, 25),
                direction=_direction(item['direction']))


def signature(weather):
    if weather.get('missing'):
        return ('missing', None)
    return ('wind', weather['speed'], weather['direction'])


def snapshot(store, scene):
    row = store.scene(scene)
    if row is None:
        raise Rejected('SCENE_NOT_FOUND')
    if row['source'] != 'joint':
        raise Rejected('SOURCE_MISMATCH')
    joint_state = json.loads(row['state'])
    if joint_state['mode'] != 'RUN':
        raise Rejected('YAW_PLAN_NOT_ALLOWED')
    position = store.get('yaw_positions', scene, 'unit', 'yaw')
    cable = store.get('cable_states', scene, 'unit', 'cable')
    if cable['locked']:
        raise Rejected('YAW_PLAN_NOT_ALLOWED')
    blades = [store.get('blade_states', scene, 'unit', f'blade{i}') for i in (1, 2, 3)]
    oil = store.get('oil_circuits', scene, 'unit', 'oil')
    bearing = store.get('bearing_states', scene, 'unit', 'bearing')
    # 与联合结算一致：风窗取当拍与之前两拍，期初更早的拍不存在时自然短于三拍。
    history = [store.observation(scene, n)
               for n in range(max(-1, row['beat'] - 2), row['beat'] + 1)]
    state = dict(heading=F(position['heading']), twist=F(cable['twist']),
                 speed=F(joint_state['speed']), oil=F(oil['temperature']),
                 bearing=F(bearing['temperature']),
                 blades=[dict(pitch=F(b['pitch']), status=b['status'],
                              generation=b['generation']) for b in blades],
                 pump=oil['pump'], cooler=oil['cooler'],
                 pump_generation=oil['pump_generation'],
                 cooler_generation=oil['cooler_generation'],
                 history=history, energy=F(0))
    state['config'] = json.loads(row['config'])
    state['beat'] = row['beat']
    return state


def simulate(state, displacement, weather, beat, config, request):
    """沿冻结规则推进一拍；任何联锁或越界都返回 None。"""
    twist = state['twist']
    if abs(twist + displacement) > 30:
        return None
    heading = (state['heading'] + displacement) % 360
    new_twist = twist + displacement
    direction = None if weather.get('missing') else weather['direction']
    error = None if direction is None else abs(yaw.wrap(F(direction) - heading))
    observations = state['history'] + [dict(beat=beat, missing=weather.get('missing', False),
                                   **({} if weather.get('missing') else
                                      dict(speed=str(weather['speed']), direction=str(weather['direction']))))]
    window = rotor.window(observations[-3:])
    blades = [dict(b) for b in state['blades']]
    pitch = rotor.calculate(config, blades, window, error, 'RUN')
    if pitch['reasons']:
        return None
    oil = dict(temperature=state['oil'], pressure=None, pump=state['pump'], cooler=state['cooler'],
               pump_generation=state['pump_generation'], cooler_generation=state['cooler_generation'])
    transmission = drive.calculate(config, oil, dict(temperature=state['bearing']), pitch['aero'],
                                   state['speed'], request, 'RUN', [])
    if transmission['reasons']:
        return None
    next_state = dict(heading=heading, twist=new_twist, speed=transmission['speed'],
                      oil=transmission['oil']['temperature'],
                      bearing=transmission['bearing']['temperature'],
                      blades=pitch['blades'], pump=state['pump'], cooler=state['cooler'],
                      pump_generation=state['pump_generation'],
                      cooler_generation=state['cooler_generation'],
                      history=observations[-3:],
                      energy=state['energy'] + transmission['energy'])
    return dict(state=next_state, energy=transmission['energy'], error=error,
                aero=pitch['aero'], torque=transmission['torque'], speed=transmission['speed'])


def build_tree(trajectories):
    root = dict(depth=0, key=(), signature=None, children={}, trajectories=[])
    nodes = [root]
    for trajectory in trajectories:
        node = root
        node['trajectories'].append(trajectory['name'])
        path = []
        for depth, weather in enumerate(trajectory['weather'], 1):
            sig = signature(weather)
            path = path + [sig]
            child = node['children'].get(sig)
            if child is None:
                child = dict(depth=depth, key=tuple(path), signature=sig, weather=weather,
                             children={}, trajectories=[])
                node['children'][sig] = child
                nodes.append(child)
            child['trajectories'].append(trajectory['name'])
            node = child
    return root, nodes


def best_continuation(node, state, initial, config, request, options):
    """返回 node 各孩子子树的最优续拍；state 是 node 拍结算后的状态。

    单孩子节点仍与其他轨迹共用观测，本拍只能选同一个位移；
    多孩子节点意味着轨迹已区分，各孩子独立模拟并选自己的最优位移。
    命令按观测树节点路径键索引。
    """
    if not node['children']:
        return {}, {name: state['energy'] for name in node['trajectories']}
    beat = initial['beat'] + node['depth'] + 1
    shared = len(node['children']) == 1
    commands, totals = {}, {}
    for child in node['children'].values():
        best = None
        for displacement in options:
            outcome = simulate(state, displacement, child['weather'], beat, config, request)
            if outcome is None:
                continue
            child_commands, child_totals = best_continuation(
                child, outcome['state'], initial, config, request, options)
            if child_commands is None:
                continue
            candidate = dict(commands={**child_commands, child['key']: displacement},
                             totals=child_totals)
            if best is None or _continuation_key(candidate, child['trajectories']) > \
                    _continuation_key(best, child['trajectories']):
                best = candidate
        if best is None:
            return None, None
        commands.update(best['commands'])
        totals.update(best['totals'])
        if shared:
            # 共用观测的孩子只能下发同一位移，各孩子的最优解必须一致。
            break
    return commands, totals


def _continuation_key(policy, names):
    vector = tuple(policy['totals'][name] for name in names)
    return (min(vector), tuple(sorted(vector, reverse=True)))


def arrangements(root, initial, config, request, options):
    """枚举首拍档位；每个档位下各已区分分支都取自己的最佳续拍。"""
    found = []
    for displacement in options:
        commands, totals = {}, {}
        ok = True
        for child in root['children'].values():
            outcome = simulate(initial, displacement, child['weather'],
                               initial['beat'] + 1, config, request)
            if outcome is None:
                ok = False
                break
            child_commands, child_totals = best_continuation(
                child, outcome['state'], initial, config, request, options)
            if child_commands is None:
                ok = False
                break
            commands.update(child_commands)
            commands[child['key']] = displacement
            totals.update(child_totals)
        if ok:
            found.append(dict(commands=commands, totals=totals, root=displacement))
    return found


def solve(root, initial, config, request, options, minimum):
    """返回满足整段交电下限的全部稳健安排。"""
    return [p for p in arrangements(root, initial, config, request, options)
            if all(p['totals'][name] >= minimum for name in p['totals'])]


def policy_vector(policy, names):
    return tuple(policy['totals'][name] for name in names)


def key_to_json(path_key):
    return [['missing'] if sig[0] == 'missing'
            else [sig[0], str(sig[1]), str(sig[2])] for sig in path_key]


def key_from_json(encoded):
    return tuple(('missing', None) if item[0] == 'missing'
                 else ('wind', F(item[1]), F(item[2])) for item in encoded)


def choose(policies, names):
    """maximin + 交电降序字典序 + 首拍位移的稳定平局规则。"""
    def key(policy):
        vector = policy_vector(policy, names)
        return (min(vector), tuple(sorted(vector, reverse=True)),
                -abs(policy['root']), -policy['root'])
    return max(policies, key=key)


def singleton_maximum(trajectory, initial, config, request, options):
    tree, nodes = build_tree([trajectory])
    policies = solve(tree, initial, config, request, options, F(0))
    if not policies:
        return F(0), None
    first_node = next(node for node in nodes if node['depth'] == 1)
    best = max(policies, key=lambda p: p['totals'][trajectory['name']])
    return best['totals'][trajectory['name']], best['commands'][first_node['key']]


def plan(store, scene, data):
    payload = normalize_plan(data)
    initial = snapshot(store, scene)
    root, _ = build_tree(payload['trajectories'])
    names = [t['name'] for t in payload['trajectories']]
    feasible = solve(root, initial, initial['config'],
                     payload['request'], payload['options'], payload['minimum'])
    maxima = {}
    for trajectory in payload['trajectories']:
        energy, first = singleton_maximum(trajectory, initial, initial['config'],
                                          payload['request'], payload['options'])
        maxima[trajectory['name']] = dict(energy=energy, first_command=first)
    all_arrangements = arrangements(root, initial, initial['config'],
                                    payload['request'], payload['options'])
    if not feasible:
        best = choose(all_arrangements, names) if all_arrangements else None
        result = dict(code='YAW_PLAN_INFEASIBLE', accepted=False, horizon=payload['horizon'],
                      minimum=payload['minimum'], trajectories=names,
                      best_effort=None if best is None else dict(
                          root=best['root'], totals=best['totals']),
                      maxima=maxima)
        return result, None
    recommended = choose(feasible, names)
    pareto = [p for p in all_arrangements if not any(
        all(p['totals'][n] <= q['totals'][n] for n in names)
        and any(p['totals'][n] < q['totals'][n] for n in names)
        for q in all_arrangements if q is not p)]
    tradeoffs = {name: dict(maximum=maxima[name]['energy'],
                            delivered=recommended['totals'][name],
                            headroom=maxima[name]['energy'] - recommended['totals'][name],
                            maximizer_first=maxima[name]['first_command'])
                 for name in names}
    ledger = dict(event=payload['event_id'], root_beat=initial['beat'], horizon=payload['horizon'],
                  options=[str(v) for v in payload['options']], request=str(payload['request']),
                  minimum=str(payload['minimum']), names=names,
                  weather={t['name']: t['weather'] for t in payload['trajectories']},
                  policy={encode(key_to_json(path_key)): str(value)
                          for path_key, value in recommended['commands'].items()},
                  recommended_root=str(recommended['root']), status='ACTIVE',
                  pending=None, entries={}, total='0', contingent=False)
    result = dict(code='OK', accepted=True, plan_event=payload['event_id'],
                  horizon=payload['horizon'], minimum=payload['minimum'],
                  recommendation=dict(basis='MAXIMIN', first_command=recommended['root'],
                                      totals=recommended['totals']),
                  feasible_arrangements=len(feasible),
                  pareto_arrangements=len(pareto),
                  pareto=[dict(first_command=p['root'], totals=p['totals']) for p in pareto],
                  arrangements=[dict(first_command=p['root'], totals=p['totals'])
                                for p in all_arrangements],
                  policy={encode(key_to_json(path_key)): value
                          for path_key, value in recommended['commands'].items()},
                  tradeoffs=tradeoffs, trajectories=names)
    return result, ledger


def load_ledger(store, scene):
    row = store.db.execute(f'SELECT data FROM {LEDGER_TABLE} WHERE scene=?', (scene,)).fetchone()
    if row is None:
        return None
    ledger = json.loads(row[0])
    ledger['options'] = [F(v) for v in ledger['options']]
    ledger['request'] = F(ledger['request'])
    ledger['minimum'] = F(ledger['minimum'])
    ledger['total'] = F(ledger['total'])
    ledger['policy'] = {key_from_json(json.loads(path_key)): F(value)
                        for path_key, value in ledger['policy'].items()}
    for name, weather in ledger['weather'].items():
        ledger['weather'][name] = [dict(w, speed=F(w['speed']), direction=F(w['direction']))
                                   if not w.get('missing') else w for w in weather]
    return ledger


def save_ledger(store, scene, ledger):
    encoded = dict(ledger)
    encoded['policy'] = {
        (key if isinstance(key, str) else encode(key_to_json(key))): str(value)
        for key, value in ledger['policy'].items()}
    store.db.execute(f'INSERT OR REPLACE INTO {LEDGER_TABLE} VALUES (?,?)',
                     (scene, encode(encoded)))


def _prefix_signatures(ledger, store, scene, pending_beat):
    """从已结算实绩还原当拍之前的风况签名序列（不含待结算拍）。"""
    signatures = []
    for actual_beat in range(ledger['root_beat'] + 1, pending_beat):
        observation = store.observation(scene, actual_beat)
        if observation.get('missing'):
            signatures.append(('missing', None))
        else:
            signatures.append(('wind', F(observation['speed']), F(observation['direction'])))
    return signatures


def _tree_command(ledger, signatures):
    """按已实现签名走工单观测树；偏离任一轨迹时返回 None。"""
    root, _ = build_tree([dict(name=name, weather=weather)
                          for name, weather in ledger['weather'].items()])
    node = root
    for sig in signatures:
        node = node['children'].get(sig)
        if node is None:
            return None
    return ledger['policy'].get(node['key'])


def contingent(ledger, store, scene, current_observation, config, request):
    """偏离工单轨迹后，从首拍实绩留下的状态出发对剩余拍做单枝重算。"""
    root_beat = ledger['root_beat']
    beat = store.scene(scene)['beat']
    offset = beat - root_beat
    remaining = [dict(missing=True) if current_observation.get('missing') else
                 dict(missing=False, speed=F(current_observation['speed']),
                      direction=F(current_observation['direction']))]
    # 更远的拍没有新观测，按最后一次实测风况投影。
    while len(remaining) < ledger['horizon'] - offset + 1:
        remaining.append(remaining[-1])
    initial = snapshot(store, scene)
    initial['beat'] = beat - 1
    initial['energy'] = ledger['total']
    initial['history'] = [store.observation(scene, n)
                          for n in range(max(-1, beat - 2), beat + 1)]
    tree, nodes = build_tree([dict(name='contingent', weather=remaining)])
    current_node = next(node for node in nodes if node['depth'] == 1)
    policies = solve(tree, initial, initial['config'], request,
                     ledger['options'], ledger['minimum'])
    if not policies:
        if not solve(tree, initial, initial['config'], request, ledger['options'], F(0)):
            raise Rejected('YAW_PLAN_INFEASIBLE')
        raise Rejected('YAW_PLAN_SHORTFALL')
    policy = max(policies, key=lambda p: (p['totals']['contingent'],
                                          -abs(p['commands'][current_node['key']])))
    return policy['commands'][current_node['key']], offset == ledger['horizon'], \
        policy['totals']['contingent']


def resolve(store, scene, ledger, current_observation, config, request, replan):
    # observe 不推进拍号：待结算拍为 beat+1；step 进入时拍号已指待结算拍。
    pending_beat = store.scene(scene)['beat'] + 1
    offset = pending_beat - ledger['root_beat']
    if not 1 <= offset <= ledger['horizon']:
        raise Rejected('YAW_PLAN_REFERENCE_MISMATCH')
    pending = ledger.get('pending')
    if pending is not None and not replan and pending['revision'] != current_observation.get('revision'):
        raise Rejected('YAW_PLAN_STALE')
    if current_observation.get('missing'):
        current = ('missing', None)
    else:
        current = ('wind', F(current_observation['speed']), F(current_observation['direction']))
    signatures = _prefix_signatures(ledger, store, scene, pending_beat) + [current]
    command = _tree_command(ledger, signatures)
    contingent_flag = False
    projected_total = None
    if command is None:
        command, _, projected_total = contingent(
            ledger, store, scene, current_observation, config, request)
        contingent_flag = True
    return command, offset == ledger['horizon'], dict(
        revision=current_observation.get('revision'), signature=list(current),
        contingent=contingent_flag, projected_total=projected_total)


def preview(store, scene, ledger, observation_row, config, request):
    """首次补录时登记待发位移；修订观测只标记旧待发位移失效，不自动替换。"""
    revision = observation_row.get('revision')
    pending = ledger.get('pending')
    if pending is not None and pending['revision'] != revision:
        ledger['pending'] = dict(pending, stale=True)
        save_ledger(store, scene, ledger)
        return dict(status='YAW_PLAN_STALE', stale_command=pending['command'],
                    stale_revision=pending['revision'])
    try:
        command, _, meta = resolve(store, scene, ledger, observation_row, config, request, True)
    except Rejected as exc:
        ledger['pending'] = None
        save_ledger(store, scene, ledger)
        return dict(status=str(exc))
    ledger['pending'] = dict(command=str(command), revision=meta['revision'],
                             signature=_json_signature(meta['signature']))
    save_ledger(store, scene, ledger)
    return dict(status='OK', command=command, revision=meta['revision'])


def _json_signature(sig):
    kind, *rest = sig
    if kind == 'missing':
        return ['missing']
    return ['wind', str(rest[0]), str(rest[1])]


def finalize(store, scene, ledger, beat, displacement, energy, revision):
    offset = beat - ledger['root_beat']
    ledger['entries'][str(offset)] = dict(beat=beat, displacement=str(displacement),
                                         energy=str(energy), revision=revision)
    ledger['total'] = ledger['total'] + energy
    ledger['pending'] = None
    if offset == ledger['horizon']:
        if ledger['total'] < ledger['minimum']:
            raise Rejected('YAW_PLAN_SHORTFALL')
        ledger['status'] = 'COMPLETE'
    save_ledger(store, scene, ledger)
    return ledger


def validate_reference(store, scene, reference):
    ledger = load_ledger(store, scene)
    if ledger is None or ledger['event'] != reference or ledger['status'] != 'ACTIVE':
        raise Rejected('YAW_PLAN_REFERENCE_MISMATCH')
    return ledger


def check_pending(ledger, observation):
    """旧观测版本签出的待发位移在观测修订后立即失效，不得结算。"""
    pending = ledger.get('pending')
    if pending is not None and pending['revision'] != observation.get('revision'):
        raise Rejected('YAW_PLAN_STALE')
