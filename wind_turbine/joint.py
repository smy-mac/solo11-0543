import json
import sqlite3
from fractions import Fraction as F

from . import drive, rotor, yaw, yaw_plan
from .exact import Rejected, digest, encode, rules
from .inputs import identity, normalize
from .store import CURRENT, FRAMES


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


def step(store, row, state, data, inject, plan_context=None):
    scene, source, beat = row['scene'], row['source'], data['beat']
    mode = state['mode'] if source == 'joint' else data.get('mode', 'BRAKED' if data.get('brake') else 'RUN')
    config = json.loads(row['config'])
    code = 'OK'
    incident = None
    frames = {}
    reasons = ['OPERATOR_STOP'] if data['stop'] else []
    failures = []

    if source in ('joint','yaw'):
        position = store.get('yaw_positions',scene,'unit','yaw')
        cable = store.get('cable_states',scene,'unit','cable')
        yaw.validate_unwind(cable,mode,data['unwind'])
    if data['restart'] and (mode != 'BRAKED' or state['generation'] != data['incident']):
        raise Rejected('STALE_OR_INACTIVE_INCIDENT')
    if source in ('joint','rotor'):
        recorded = store.observation(scene,beat)
        if 'observation_ref' in data and recorded.get('event_id') != data['observation_ref']:
            raise Rejected('OBSERVATION_REFERENCE_MISMATCH')
        if 'revision' in recorded and not {'observation_ref','observation'}.intersection(data):
            raise Rejected('OBSERVATION_REFERENCE_REQUIRED')
        if 'observation' in data:
            if 'revision' in recorded:
                raise Rejected('OBSERVATION_ALREADY_RECORDED')
            store.observe(scene,source,beat,data['event_id'],data['observation'])
        weather = rotor.window([store.observation(scene,n) for n in range(beat-2,beat+1)])
    if source in ('joint','yaw'):
        direction = weather['observations'][-1].get('direction') if source == 'joint' else data['direction']
        if plan_context is None:
            alignment = yaw.calculate(position,cable,direction,data['unwind'])
        else:
            alignment = yaw.command(position,cable,direction,plan_context['command'])
        frames['yaw'] = alignment
        reasons.extend(alignment['reasons'])
    if source in ('joint','rotor'):
        blades = [store.get('blade_states',scene,'unit',f'blade{i}') for i in (1,2,3)]
        error = alignment['error'] if source == 'joint' else F(data['yaw_error'])
        pitch = rotor.calculate(config,blades,weather,error,mode)
        pitch['movements'] = [F(after['pitch'])-F(before['pitch']) for before,after in zip(blades,pitch['blades'])]
        frames['rotor'] = pitch
        reasons.extend(pitch['reasons'])
    if source in ('joint','drive'):
        oil = store.get('oil_circuits',scene,'unit','oil')
        bearing = store.get('bearing_states',scene,'unit','bearing')
        aero, speed = (pitch['aero'],state['speed']) if source == 'joint' else (data['aero'],data['speed'])
        transmission = drive.calculate(config,oil,bearing,aero,speed,data['request'],mode,reasons)
        frames['drive'] = transmission
        reasons.extend(transmission['reasons'])
        state.update(speed=transmission['speed'], energy=F(state['energy'])+transmission['energy'])
    if source == 'rotor':
        state['speed'] = rotor.speed(state['speed'],pitch['aero'],0,mode=='BRAKED' or reasons)
    if source in ('rotor','joint'):
        pitch['speed'] = state['speed']
    if source == 'joint' and mode == 'BRAKED':
        failures = qualification(weather,pitch,alignment,transmission,reasons)
    if source != 'joint':
        state['mode'] = 'BRAKED' if reasons else mode
    else:
        code, incident = transition(store,row,state,data,reasons,failures)
    for name in ('rotor','yaw','drive'):
        if name == 'drive' and inject and source == 'joint':
            raise sqlite3.OperationalError('injected interruption before drive frame')
        if name in frames:
            value = frames[name]
            value.update(scene=scene,source=source,beat=beat,event_id=data['event_id'], mode_in=mode,
                         mode_out=state['mode'], interlocks=reasons, qualification_failures=failures,
                         qualified=(source=='joint' and mode=='BRAKED' and not failures), count=state['count'],
                         incident=state['generation'], code=code)
            store.put(name+'_frames',scene,source,beat,value)
    if 'rotor' in frames:
        for i, blade in enumerate(pitch['blades'],1):
            store.put('blade_states',scene,source,f'blade{i}',blade)
    if 'yaw' in frames:
        store.put('yaw_positions',scene,source,'yaw',alignment['position'])
        store.put('cable_states',scene,source,'cable',alignment['cable'])
    if 'drive' in frames:
        store.put('oil_circuits',scene,source,'oil',transmission['oil'])
        store.put('bearing_states',scene,source,'bearing',transmission['bearing'])
    if plan_context is not None:
        yaw_plan.finalize(store,scene,plan_context['ledger'],beat,plan_context['command'],
                         transmission['energy'],plan_context['revision'])
    return dict(code=code, reasons=reasons, frames=frames), incident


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
                if action in ('step','observe') and data['beat'] != beat+1:
                    raise Rejected('BEAT_CONFLICT')
                if action == 'observe':
                    result['observation'] = store.observe(scene,source,data['beat'],event,data['observation'])
                    if source == 'joint':
                        ledger = yaw_plan.load_ledger(store,scene)
                        if ledger is not None and ledger['status'] == 'ACTIVE':
                            result['plan_preview'] = yaw_plan.preview(
                                store,scene,ledger,result['observation'],
                                json.loads(row['config']),ledger['request'])
                elif action == 'service':
                    result['service'] = service(store,scene,source,data,state)
                elif action == 'plan':
                    if source != 'joint':
                        raise Rejected('SOURCE_MISMATCH')
                    plan_result, ledger = yaw_plan.plan(store,scene,data)
                    result.update(plan_result)
                    accepted = plan_result['accepted']
                    if not accepted:
                        raise Rejected(plan_result['code'])
                    yaw_plan.save_ledger(store,scene,ledger)
                else:
                    plan_context = None
                    if source == 'joint' and data.get('yaw_plan'):
                        ledger = yaw_plan.validate_reference(store,scene,data['yaw_plan'])
                        observed = store.observation(scene,data['beat'])
                        if not data.get('replan',False):
                            yaw_plan.check_pending(ledger,observed)
                        command, _, meta = yaw_plan.resolve(
                            store,scene,ledger,observed,json.loads(row['config']),
                            F(data['request']),data.get('replan',False))
                        plan_context = dict(ledger=ledger,command=command,
                                            revision=observed.get('revision'),meta=meta)
                        result['plan_command'] = str(command)
                        result['plan_contingent'] = meta['contingent']
                    if 'observation_ref' in data:
                        recorded = store.observation(scene,data['beat'])
                        if recorded.get('event_id') != data['observation_ref']:
                            raise Rejected('OBSERVATION_REFERENCE_MISMATCH')
                    step_result, incident = step(store,row,state,data,inject,plan_context)
                    result.update(step_result)
                    beat += 1
                if action != 'plan':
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
        ledger = store.db.execute(f'SELECT data FROM {yaw_plan.LEDGER_TABLE} WHERE scene=?',(scene,)).fetchone()
        result['plan'] = None if ledger is None else json.loads(ledger[0])
    return result
