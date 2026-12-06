import copy
import json
import sqlite3
from fractions import Fraction as F

from . import drive, rotor, yaw
from .exact import Rejected, digest, encode, rules
from .inputs import identity, normalize
from .store import CURRENT, FRAMES

MAX_PAYBACK_BEATS = 4


def seed(store, scene, source, data, config):
    initial = data['initial']
    state = dict(mode=initial['mode'], speed=initial['speed'], count=0, generation=0, energy='0')
    if state['mode'] == 'BRAKED':
        state['generation'] = 1
    store.db.execute('INSERT INTO scenarios VALUES (?,?,?,?,?,?,?,?)',
                     (scene,source,encode(initial),encode(config),digest(config),0,0,encode(state)))
    if state['generation']:
        store.put('incidents',scene,source,1,dict(opened=0, closed=None, reasons=[], episodes=[]))
    for index, pitch in enumerate(initial['pitches'],1):
        jammed = index in initial['jammed']
        store.put('blade_states',scene,source,f'blade{index}',dict(pitch=pitch,status='JAMMED' if jammed else 'READY',generation=int(jammed)))
    store.put('yaw_positions',scene,source,'yaw',dict(heading=initial['heading']))
    store.put('cable_states',scene,source,'cable',dict(twist=initial['twist'],locked=initial['locked'],mode='ALIGN'))
    store.put('oil_circuits',scene,source,'oil',dict(temperature=initial['oil'],pressure=None,
              pump='FAILED' if initial['pump_failed'] else 'READY',cooler='FAILED' if initial['cooler_failed'] else 'READY',
              pump_generation=int(initial['pump_failed']),cooler_generation=int(initial['cooler_failed'])))
    store.put('bearing_states',scene,source,'bearing',dict(temperature=initial['bearing']))
    for beat, value in sorted(initial['history'].items(), key=lambda pair: int(pair[0])):
        store.observe(scene,source,int(beat),data['event_id'],value)
    return state


def service(store, scene, source, data, state):
    unit = data['component']
    blade = unit.startswith('blade')
    table, key = ('blade_states',unit) if blade else ('oil_circuits','oil')
    current = store.get(table,scene,'unit',key)
    status, generation = ('status','generation') if blade else (unit,unit+'_generation')
    if data['operation'] == 'repair':
        if data['generation'] != current[generation] or current[status] == 'READY':
            raise Rejected('STALE_FAULT_GENERATION')
        if state['mode'] != 'BRAKED':
            raise Rejected('REPAIR_REQUIRES_BRAKED')
        current[status] = 'READY'
    else:
        current[generation] += 1
        current[status] = 'JAMMED' if blade else 'FAILED'
    store.put(table,scene,source,key,current)
    state['count'] = 0
    return dict(component=unit, status=current[status], generation=current[generation])


def qualification(weather, pitch, alignment, transmission, reasons):
    failures = list(reasons)
    tests = {'WIND_MEAN_HIGH': weather['mean'] is not None and weather['mean'] > 10,
             'BLADES_NOT_FEATHERED': any(F(b['pitch']) != 30 for b in pitch['blades']),
             'YAW_ERROR': alignment['error'] is None or alignment['error'] > 10,
             'UNWINDING': alignment['unwinding'],
             'RESTART_TEMPERATURE': max(transmission['oil']['temperature'],transmission['bearing']['temperature']) > 50}
    failures.extend(reason for reason, failed in tests.items() if failed)
    return failures


def transition(store, row, state, data, reasons, failures):
    scene, beat = row['scene'], data['beat']
    old_mode, generation = state['mode'], state['generation']
    incident = store.get('incidents',scene,'generation',generation)
    code = 'OK'
    if reasons:
        if incident is None or incident['closed'] is not None:
            generation += 1
            incident = dict(opened=beat,closed=None,reasons=[],episodes=[])
        incident['reasons'] = sorted(set(incident['reasons']) | set(reasons))
        incident['episodes'].append(dict(beat=beat, old_mode=old_mode, reasons=reasons, event_id=data['event_id']))
        state.update(mode='BRAKED',count=0,generation=generation)
    elif old_mode == 'LIMITED':
        state.update(mode='RUN',count=0)
        incident['closed'] = beat
    elif old_mode == 'BRAKED':
        state['count'] = 0 if failures else min(2,state['count']+1)
        if data['restart'] and state['count'] == 2:
            state['mode'] = 'LIMITED'
    if data['restart'] and state['mode'] != 'LIMITED':
        code = 'RESTART_NOT_READY'
    return code, incident


def physics(context, data, weather, reasons):
    """Pure beat physics shared by ordinary steps and inertia-support trials.

    Mutates the mutable parts of ``context`` (blades, position, cable, oil,
    bearing, speed and joint state) and returns the produced frames together
    with interlock reasons and restart qualification failures.
    """
    source, config, mode = context['source'], context['config'], context['mode']
    state = context['state']
    frames = {}
    failures = []
    if source in ('joint', 'yaw'):
        yaw.validate_unwind(context['cable'], mode, data['unwind'])
    if source in ('joint', 'yaw'):
        direction = weather['observations'][-1].get('direction') if source == 'joint' else data['direction']
        alignment = yaw.calculate(context['position'], context['cable'], direction, data['unwind'])
        frames['yaw'] = alignment
        reasons.extend(alignment['reasons'])
    if source in ('joint', 'rotor'):
        blades = context['blades']
        error = alignment['error'] if source == 'joint' else F(data['yaw_error'])
        pitch = rotor.calculate(config, blades, weather, error, mode)
        pitch['movements'] = [F(after['pitch']) - F(before['pitch']) for before, after in zip(blades, pitch['blades'])]
        frames['rotor'] = pitch
        reasons.extend(pitch['reasons'])
    if source in ('joint', 'drive'):
        oil = context['oil']
        bearing = context['bearing']
        aero, speed = (pitch['aero'], context['speed']) if source == 'joint' else (data['aero'], data['speed'])
        transmission = drive.calculate(config, oil, bearing, aero, speed, data['request'], mode, reasons)
        frames['drive'] = transmission
        reasons.extend(transmission['reasons'])
        context['speed'] = transmission['speed']
        state.update(speed=transmission['speed'], energy=F(state['energy']) + transmission['energy'])
    if source == 'rotor':
        context['speed'] = rotor.speed(context['speed'], pitch['aero'], 0, mode == 'BRAKED' or reasons)
    if source in ('rotor', 'joint'):
        pitch['speed'] = context['speed']
    if source == 'joint' and mode == 'BRAKED':
        failures = qualification(weather, pitch, alignment, transmission, reasons)
    mode_out = mode if source == 'joint' else ('BRAKED' if reasons else mode)
    return frames, reasons, failures, mode_out


def joint_context(store, scene):
    row = store.scene(scene)
    state = json.loads(row['state'])
    return dict(scene=scene, source='joint', config=json.loads(row['config']),
                blades=[store.get('blade_states', scene, 'unit', f'blade{i}') for i in (1, 2, 3)],
                position=store.get('yaw_positions', scene, 'unit', 'yaw'),
                cable=store.get('cable_states', scene, 'unit', 'cable'),
                oil=store.get('oil_circuits', scene, 'unit', 'oil'),
                bearing=store.get('bearing_states', scene, 'unit', 'bearing'),
                state=state, speed=F(state['speed']), mode=state['mode'])


def hydrate_context(record):
    """Rebuild live Fraction values in a context restored from a JSON record."""
    context = record['context']
    context['speed'] = F(context['speed'])
    context['state']['speed'] = F(context['state']['speed'])
    context['state']['energy'] = F(context['state']['energy'])
    for blade in context['blades']:
        blade['pitch'] = F(blade['pitch'])
    context['position']['heading'] = F(context['position']['heading'])
    context['cable']['twist'] = F(context['cable']['twist'])
    context['oil']['temperature'] = F(context['oil']['temperature'])
    if context['oil'].get('pressure') is not None:
        context['oil']['pressure'] = F(context['oil']['pressure'])
    context['bearing']['temperature'] = F(context['bearing']['temperature'])
    return context


def persist_frames(store, row, data, state, frames, mode_in, mode_out, reasons, failures, code, inject=False):
    scene, source, beat = row['scene'], row['source'], data['beat']
    for name in ('rotor', 'yaw', 'drive'):
        if name == 'drive' and inject and source == 'joint':
            raise sqlite3.OperationalError('injected interruption before drive frame')
        if name in frames:
            value = frames[name]
            value.update(scene=scene, source=source, beat=beat, event_id=data['event_id'], mode_in=mode_in,
                         mode_out=mode_out, interlocks=reasons, qualification_failures=failures,
                         qualified=(source == 'joint' and mode_in == 'BRAKED' and not failures), count=state['count'],
                         incident=state['generation'], code=code)
            store.put(name + '_frames', scene, source, beat, value)
    if 'rotor' in frames:
        for i, blade in enumerate(frames['rotor']['blades'], 1):
            store.put('blade_states', scene, source, f'blade{i}', blade)
    if 'yaw' in frames:
        store.put('yaw_positions', scene, source, 'yaw', frames['yaw']['position'])
        store.put('cable_states', scene, source, 'cable', frames['yaw']['cable'])
    if 'drive' in frames:
        store.put('oil_circuits', scene, source, 'oil', frames['drive']['oil'])
        store.put('bearing_states', scene, source, 'bearing', frames['drive']['bearing'])


def adopt_observation(store, row, data, allow_recorded=False):
    scene, beat = row['scene'], data['beat']
    recorded = store.observation(scene, beat)
    if 'observation_ref' in data and recorded.get('event_id') != data['observation_ref']:
        raise Rejected('OBSERVATION_REFERENCE_MISMATCH')
    if 'revision' in recorded:
        if not allow_recorded and not {'observation_ref', 'observation'}.intersection(data):
            raise Rejected('OBSERVATION_REFERENCE_REQUIRED')
        if 'observation' in data and not allow_recorded:
            raise Rejected('OBSERVATION_ALREADY_RECORDED')
    elif 'observation' in data:
        store.observe(scene, row['source'], beat, data['event_id'], data['observation'])
    return rotor.window([store.observation(scene, n) for n in range(beat - 2, beat + 1)])


def step(store, row, state, data, inject, allow_recorded=False):
    scene, source, beat = row['scene'], row['source'], data['beat']
    mode = state['mode'] if source == 'joint' else data.get('mode', 'BRAKED' if data.get('brake') else 'RUN')
    config = json.loads(row['config'])
    code = 'OK'
    incident = None
    reasons = ['OPERATOR_STOP'] if data['stop'] else []
    failures = []

    if source in ('joint', 'yaw'):
        cable = store.get('cable_states', scene, 'unit', 'cable')
        yaw.validate_unwind(cable, mode, data['unwind'])
    if data['restart'] and (mode != 'BRAKED' or state['generation'] != data['incident']):
        raise Rejected('STALE_OR_INACTIVE_INCIDENT')
    if source in ('joint', 'rotor'):
        weather = adopt_observation(store, row, data, allow_recorded=allow_recorded)
    context = dict(scene=scene, source=source, config=config,
                   blades=[store.get('blade_states', scene, 'unit', f'blade{i}') for i in (1, 2, 3)],
                   position=store.get('yaw_positions', scene, 'unit', 'yaw'),
                   cable=store.get('cable_states', scene, 'unit', 'cable'),
                   oil=store.get('oil_circuits', scene, 'unit', 'oil'),
                   bearing=store.get('bearing_states', scene, 'unit', 'bearing'),
                   state=state, speed=F(state['speed']), mode=mode)
    frames, reasons, failures, mode_out = physics(context, data, weather if source in ('joint', 'rotor') else None, reasons)
    if source != 'joint':
        state['mode'] = mode_out
    else:
        code, incident = transition(store, row, state, data, reasons, failures)
    persist_frames(store, row, data, state, frames, mode, state['mode'], reasons, failures, code, inject)
    return dict(code=code, reasons=reasons, frames=frames), incident


def active_support(store, scene):
    row = store.db.execute(
        'SELECT support_event, data FROM supports WHERE scene=? ORDER BY support_event', (scene,)).fetchall()
    open_rows = [r for r in row if json.loads(r['data'])['status'] == 'OPEN']
    return open_rows[-1] if open_rows else None


def trial_beat(context, data, weather):
    """Run one beat on an isolated joint context; never touches the store."""
    trial = copy.deepcopy(context)
    frames, reasons, failures, _ = physics(trial, data, weather, [])
    return trial, frames, reasons, failures


def forecast_observation(store, scene, beat, weather, support_beat):
    recorded = store.observation(scene, beat)
    if 'revision' in recorded:
        return recorded
    index = beat - support_beat
    if 0 <= index < len(weather):
        return dict(weather[index], beat=beat)
    return dict(beat=beat, missing=True)


def trial_weather(store, scene, beat, weather, support_beat):
    return rotor.window([forecast_observation(store, scene, n, weather, support_beat)
                         for n in range(beat - 2, beat + 1)])


def enumerate_plans(store, scene, support_beat, application, actual, baseline, first_request=None):
    """Enumerate completable payback arrangements from the two live tracks.

    Returns feasible plans as tuples ``(requests, gaps, settle_beat)`` ordered
    by the stable default trade-off: earliest speed recovery first, then the
    smallest largest single-beat delivery gap, then the lexicographically
    smallest request sequence.
    """
    horizon = len(application['baseline_requests'])
    slots = application['payback_requests']
    limit = F(application['payback_shortfall_limit'])
    weather = application['weather']
    fixed = [] if first_request is None else [F(first_request)]

    def beat_data(beat, request):
        return dict(event_id='trial', request=F(request), stop=False, restart=False, unwind=False)

    feasible = []

    def search(index, act_ctx, base_ctx, requests, gaps, settle):
        beat = support_beat + 1 + index
        if settle is not None:
            feasible.append((requests, gaps, settle))
            return
        if index >= horizon - 1:
            return
        for request in slots[index]:
            if index < len(fixed) and F(request) != fixed[index]:
                continue
            weather_now = trial_weather(store, scene, beat, weather, support_beat)
            next_base, base_frames, base_reasons, _ = trial_beat(
                base_ctx, beat_data(beat, application['baseline_requests'][beat - support_beat]), weather_now)
            next_act, act_frames, act_reasons, _ = trial_beat(act_ctx, beat_data(beat, request), weather_now)
            gap = F(base_frames['drive']['energy']) - F(act_frames['drive']['energy'])
            if gap > limit or gap < 0 or base_reasons or act_reasons:
                continue
            new_settle = settle
            if F(next_act['speed']) >= F(next_base['speed']):
                new_settle = beat
            search(index + 1, next_act, next_base, requests + [F(request)], gaps + [gap], new_settle)

    search(0, actual, baseline, [], [], None)
    unique = {tuple(str(r) for r in requests): (requests, gaps, settle)
              for requests, gaps, settle in feasible}
    ordered = list(unique.values())
    ordered.sort(key=lambda plan: (plan[2], max(plan[1]), tuple(str(r) for r in plan[0])))
    return ordered


def snapshot(track, frames, reasons, failures):
    return dict(context=track, frames=frames, reasons=reasons, qualification_failures=failures)


def store_support_state(store, scene, source, support_event, track, beat, record):
    store.db.execute('INSERT INTO support_states VALUES (?,?,?,?,?,?)',
                     (scene, source, support_event, track, beat, encode(record)))


def open_support(store, row, state, data):
    scene, source, beat = row['scene'], row['source'], data['beat']
    application = data['application']
    horizon = len(application['baseline_requests'])
    if horizon - 1 > MAX_PAYBACK_BEATS:
        raise Rejected('PAYBACK_WINDOW_TOO_LONG')
    if state['mode'] != 'RUN':
        raise Rejected('SUPPORT_REQUIRES_RUNNING')
    if active_support(store, scene) is not None:
        raise Rejected('SUPPORT_ALREADY_OPEN')
    origin = joint_context(store, scene)
    weather = adopt_observation(store, row, data)
    support_data = dict(event_id='trial', request=F(application['support_request']),
                        stop=False, restart=False, unwind=False)
    baseline_data = dict(event_id='trial', request=F(application['baseline_requests'][0]),
                         stop=False, restart=False, unwind=False)
    actual, act_frames, act_reasons, act_failures = trial_beat(origin, support_data, weather)
    baseline, base_frames, base_reasons, base_failures = trial_beat(origin, baseline_data, weather)
    extra = F(act_frames['drive']['energy']) - F(base_frames['drive']['energy'])
    if extra < F(application['min_extra_energy']) or act_reasons or base_reasons:
        raise Rejected('SUPPORT_ENERGY_NOT_DELIVERED')
    if F(actual['speed']) >= F(baseline['speed']):
        raise Rejected('SUPPORT_SPEED_NOT_BORROWED')
    plans = enumerate_plans(store, scene, beat, application, actual, baseline)
    if not plans:
        raise Rejected('SUPPORT_NO_COMPLETABLE_PLAN')
    requests, gaps, settle_beat = plans[0]
    # The real track becomes the official joint performance of the support beat.
    state.update(speed=actual['state']['speed'], energy=actual['state']['energy'])
    persist_frames(store, row, data, state, act_frames, origin['mode'], state['mode'],
                   act_reasons, act_failures, 'OK')
    support_event = data['event_id']
    record = dict(support_event=support_event, support_beat=beat, status='OPEN',
                  application=application,
                  plan=dict(requests=[str(r) for r in requests],
                            gaps=[str(g) for g in gaps], settle_beat=settle_beat,
                            max_gap=str(max(gaps))),
                  delivered=[dict(beat=beat, request=str(F(application['support_request'])),
                                  baseline_energy=str(base_frames['drive']['energy']),
                                  actual_energy=str(act_frames['drive']['energy']),
                                  gap=str(-extra))],
                  settled_beat=None, defaulted_beat=None, eligible_beat=settle_beat + 1)
    store.db.execute('INSERT INTO supports VALUES (?,?,?,?)', (scene, source, support_event, encode(record)))
    store_support_state(store, scene, source, support_event, 'actual', beat,
                        snapshot(actual, act_frames, act_reasons, act_failures))
    store_support_state(store, scene, source, support_event, 'baseline', beat,
                        snapshot(baseline, base_frames, base_reasons, base_failures))
    return dict(support=dict(support_event=support_event, status='OPEN', support_beat=beat,
                plan=record['plan'], eligible_beat=record['eligible_beat'],
                extra_energy=str(extra),
                actual=dict(energy=str(act_frames['drive']['energy']), speed=str(actual['speed'])),
                baseline=dict(energy=str(base_frames['drive']['energy']), speed=str(baseline['speed'])))), record


def mark_default(store, scene, support_event, record, beat, reason):
    record.update(status='DEFAULTED', defaulted_beat=beat, default_reason=reason, eligible_beat=beat + 1)
    store.db.execute('UPDATE supports SET data=? WHERE scene=? AND support_event=?',
                     (encode(record), scene, support_event))


def payback_step(store, row, state, data, support_row, inject):
    scene = row['scene']
    support_event = support_row['support_event']
    record = json.loads(support_row['data'])
    application = record['application']
    support_beat = record['support_beat']
    beat = data['beat']
    index = beat - support_beat - 1
    slots = application['payback_requests']
    if index >= len(slots):
        raise Rejected('SUPPORT_WINDOW_EXPIRED')
    if F(data['request']) not in {F(r) for r in slots[index]}:
        raise Rejected('REQUEST_NOT_IN_PAYBACK_OPTIONS')
    weather = adopt_observation(store, row, data, allow_recorded=True)
    stored = {row2['track']: json.loads(row2['data']) for row2 in
              store.db.execute('SELECT track,data FROM support_states WHERE scene=? AND support_event=? AND beat=?',
                               (scene, support_event, beat - 1))}
    actual_origin = hydrate_context(stored['actual'])
    baseline_origin = hydrate_context(stored['baseline'])
    trial_data = dict(event_id=data['event_id'], request=F(data['request']),
                      stop=False, restart=False, unwind=False)
    baseline_data = dict(event_id=data['event_id'],
                         request=F(application['baseline_requests'][beat - support_beat]),
                         stop=False, restart=False, unwind=False)
    actual, act_frames, act_reasons, act_failures = trial_beat(actual_origin, trial_data, weather)
    baseline, base_frames, base_reasons, base_failures = trial_beat(baseline_origin, baseline_data, weather)
    gap = F(base_frames['drive']['energy']) - F(act_frames['drive']['energy'])
    limit = F(application['payback_shortfall_limit'])
    recovered = F(actual['speed']) >= F(baseline['speed'])
    # 先在试算轨迹上完成全部校验；只有可入账的安排才写正式实绩，
    # 这样被退回的拍不会在正式帧表里留下残迹，重试也不会撞唯一约束。
    if not data['stop']:
        if gap > limit or gap < 0:
            raise Rejected('PAYBACK_SHORTFALL_EXCEEDED')
        if act_reasons or base_reasons:
            default_outcome = 'NO_COMPLETABLE_ARRANGEMENT'
        else:
            plans = enumerate_plans(store, scene, support_beat, application, actual, baseline,
                                    first_request=data['request']) if not recovered else []
            default_outcome = None if recovered or plans else 'NO_COMPLETABLE_ARRANGEMENT'
    else:
        default_outcome = 'OPERATOR_STOP'
    # The ordinary joint step writes the real performance of this beat.
    result, incident = step(store, row, state, data, inject, allow_recorded=True)
    if default_outcome is not None:
        mark_default(store, scene, support_event, record, beat, default_outcome)
        result['support'] = dict(support_event=support_event, status='DEFAULTED',
                                 defaulted_beat=beat, default_reason=default_outcome,
                                 eligible_beat=beat + 1)
        return result, incident
    if recovered:
        settle_beat = beat
    else:
        _, gaps, settle_beat = plans[0]
    store_support_state(store, scene, row['source'], support_event, 'actual', beat,
                        snapshot(actual, act_frames, act_reasons, act_failures))
    store_support_state(store, scene, row['source'], support_event, 'baseline', beat,
                        snapshot(baseline, base_frames, base_reasons, base_failures))
    record['delivered'].append(dict(
        beat=beat, request=str(F(data['request'])),
        baseline_energy=str(base_frames['drive']['energy']),
        actual_energy=str(act_frames['drive']['energy']), gap=str(gap)))
    if not recovered:
        record['plan'] = dict(
            requests=[str(r) for r in plans[0][0]], gaps=[str(g) for g in gaps],
            settle_beat=settle_beat, max_gap=str(max(F(record['plan']['max_gap']), gap)))
    else:
        record['plan']['settle_beat'] = beat
    result['support'] = dict(support_event=support_event, status='OPEN',
                             gap=str(gap), max_gap=record['plan']['max_gap'])
    if recovered:
        record.update(status='SETTLED', settled_beat=beat, eligible_beat=beat + 1)
        result['support'].update(status='SETTLED', settled_beat=beat, eligible_beat=beat + 1)
    store.db.execute('UPDATE supports SET data=? WHERE scene=? AND support_event=?',
                     (encode(record), scene, support_event))
    return result, incident


def submit(store, scene, action, raw, source='joint', inject=False):
    store.check()
    return apply(store, identity(scene), action, normalize(action,raw,source),source,inject=inject)


def apply(store, scene, action, data, source, config=None, inject=False):
    event = data['event_id']
    payload = encode(dict(action=action,scene=scene,source=source,data=data))
    with store.transaction():
        row = store.scene(scene)
        if row is not None:
            existing = store.db.execute('SELECT payload,result FROM receipts WHERE scene=? AND event=?', (scene,event)).fetchone()
            if existing:
                if existing['payload'] != payload:
                    return dict(code='EVENT_CONFLICT', accepted=False, scene=scene, event_id=event,
                                source=row['source'], beat=row['beat'],version=row['version'],state=json.loads(row['state']))
                return json.loads(existing['result'])
        if row is None and action != 'create':
            return dict(code='SCENE_NOT_FOUND',accepted=False,scene=scene,event_id=event)
        beat = row['beat'] if row else 0
        version = row['version'] if row else 0
        state = json.loads(row['state']) if row else None
        accepted = True
        result = dict(code='OK')
        incident = None
        try:
            if row is not None and row['source'] != source:
                raise Rejected('SOURCE_MISMATCH')
            if version != data['version']:
                raise Rejected('VERSION_CONFLICT')
            if action == 'create':
                if row:
                    raise Rejected('SCENE_EXISTS')
                state = seed(store,scene,source,data,config if config is not None else rules())
            else:
                if action in ('step','observe','support') and data['beat'] != beat+1:
                    raise Rejected('BEAT_CONFLICT')
                if action == 'observe':
                    result['observation'] = store.observe(scene,source,data['beat'],event,data['observation'])
                elif action == 'service':
                    if active_support(store, scene) is not None:
                        raise Rejected('SUPPORT_STILL_OPEN')
                    result['service'] = service(store,scene,source,data,state)
                elif action == 'support':
                    if source != 'joint':
                        raise Rejected('SOURCE_MISMATCH')
                    support_result, _ = open_support(store,row,state,data)
                    result.update(support_result)
                    beat += 1
                else:
                    open_row = active_support(store, scene)
                    if open_row is not None:
                        if data['restart'] or data['unwind']:
                            raise Rejected('SUPPORT_STILL_OPEN')
                        result, incident = payback_step(store,row,state,data,open_row,inject)
                    else:
                        result, incident = step(store,row,state,data,inject)
                    beat += 1
                version += 1
                store.db.execute('UPDATE scenarios SET beat=?,version=?,state=? WHERE scene=?',
                                 (beat,version,encode(state),scene))
                if incident is not None:
                    store.put('incidents',scene,source,state['generation'],incident)
        except Rejected as exc:
            accepted = False
            result['code'] = str(exc)
        result.update(scene=scene, source=row['source'] if row else source, event_id=event, accepted=accepted,
                      beat=beat, version=version, state=state)
        if row is not None or accepted:
            seq = store.db.execute('SELECT coalesce(max(seq),0)+1 FROM receipts').fetchone()[0]
            result['sequence'] = seq
            store.db.execute('INSERT INTO receipts VALUES (?,?,?,?,?,?)',
                             (seq,scene,result['source'],event,payload,encode(result)))
        return json.loads(encode(result))


def show(store, scene, subsystem=None, beat=None):
    store.check()
    row = store.scene(scene)
    if row is None or (subsystem is None and row['source'] != 'joint'):
        raise Rejected('SCENE_NOT_FOUND')
    if subsystem and row['source'] not in ('joint',subsystem):
        raise Rejected('SOURCE_MISMATCH')
    result = dict(scene=scene,source=row['source'],beat=row['beat'],version=row['version'],state=json.loads(row['state']),
                  rules_version=json.loads(row['config'])['version'],rules_digest=row['config_digest'])
    tables = [subsystem+'_frames'] if subsystem else FRAMES
    result['frames'] = {}
    for table in tables:
        sql = f'SELECT data FROM {table} WHERE scene=?'
        params = (scene,)
        if beat is not None:
            sql += ' AND beat=?'
            params += (beat,)
        result['frames'][table.removesuffix('_frames')] = [json.loads(r[0]) for r in store.db.execute(sql+' ORDER BY beat',params)]
    owned = dict(rotor=('blade_states',),yaw=('yaw_positions','cable_states'),drive=('oil_circuits','bearing_states'))
    result['current'] = {table: {r['unit']:json.loads(r['data']) for r in store.db.execute(
        f'SELECT unit,data FROM {table} WHERE scene=? ORDER BY unit',(scene,))}
        for table in (CURRENT if subsystem is None else owned[subsystem])}
    result['incidents'] = [dict(json.loads(r['data']), generation=r['generation']) for r in store.db.execute(
        'SELECT * FROM incidents WHERE scene=? ORDER BY generation',(scene,))]
    if subsystem is None:
        result['supports'] = supports_view(store, scene, beat)
        result['support_available'] = active_support(store, scene) is None
    return result


def supports_view(store, scene, beat=None):
    view = []
    rows = store.db.execute('SELECT support_event, data FROM supports WHERE scene=? ORDER BY support_event', (scene,))
    for row in rows:
        record = json.loads(row['data'])
        entry = dict(record)
        conditions = 'scene=? AND support_event=?'
        params = [scene, row['support_event']]
        if beat is not None:
            conditions += ' AND beat<=?'
            params.append(beat)
        tracks = {}
        for state_row in store.db.execute(
                f'SELECT track,beat,data FROM support_states WHERE {conditions} ORDER BY beat,track', params):
            tracks.setdefault(state_row['track'], []).append(
                dict(beat=state_row['beat'], **json.loads(state_row['data'])))
        entry['tracks'] = tracks
        view.append(entry)
    return view
