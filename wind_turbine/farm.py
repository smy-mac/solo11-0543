import json
from fractions import Fraction as F

from . import joint
from .exact import InputError, Rejected, encode, number
from .inputs import fields, identity, integer, normalize, observation
from .store import CURRENT, Store

WAKE_TORQUE = F(4)
WAKE_DROP = F(6)
SNAPSHOT_TABLES = ('scenarios', 'wind_observations', 'incidents', *CURRENT)


def measured(value):
    result = observation(value)
    if result.get('missing'):
        raise InputError('inflow observations must be measured')
    return dict(speed=result['speed'], direction=result['direction'])


def beat_key(value):
    if not isinstance(value, str) or not value.isdigit() or str(int(value)) != value or int(value) < 1:
        raise InputError('inflow beats must be positive integers')
    return value


def normalize_sign(data):
    fields(data, ('slip', 'scenes', 'inflow', 'levels', 'request2', 'feeder'))
    result = dict(slip=identity(data['slip']))
    scenes = data['scenes']
    fields(scenes, ('A', 'B'))
    result['scenes'] = dict(A=identity(scenes['A']), B=identity(scenes['B']))
    if result['scenes']['A'] == result['scenes']['B']:
        raise InputError('upwind and downwind scenes must differ')
    inflow = data['inflow']
    fields(inflow, ('A', 'B'))
    result['inflow'] = {}
    for side in ('A', 'B'):
        window = inflow[side]
        if not isinstance(window, dict) or not window:
            raise InputError('inflow must map beats to observations')
        result['inflow'][side] = {beat_key(key): measured(value) for key, value in window.items()}
    levels = data['levels']
    fields(levels, ('A', 'B'))
    result['levels'] = {}
    for side in ('A', 'B'):
        options = levels[side]
        if not isinstance(options, list):
            raise InputError('levels must be arrays')
        parsed = sorted({F(number(x, 0, 8)) for x in options})
        if not 1 <= len(parsed) <= 5:
            raise InputError('each turbine may offer one to five request levels')
        result['levels'][side] = [str(x) for x in parsed]
    request2 = data['request2']
    fields(request2, ('A', 'B'))
    result['request2'] = {side: number(request2[side], 0, 8) for side in ('A', 'B')}
    feeder = data['feeder']
    fields(feeder, ('beat1', 'beat2'))
    first, second = feeder['beat1'], feeder['beat2']
    fields(first, ('min', 'max'))
    fields(second, ('min',))
    low, high = F(number(first['min'], 0, 10**6)), F(number(first['max'], 0, 10**6))
    if low > high:
        raise InputError('beat1 feeder minimum exceeds maximum')
    result['feeder'] = dict(beat1=dict(min=str(low), max=str(high)),
                            beat2=dict(min=number(second['min'], 0, 10**6)))
    return result


def normalize_post(data):
    fields(data, ('slip', 'beat'), ('requests',))
    result = dict(slip=identity(data['slip']), beat=integer(data['beat'], 1))
    if 'requests' in data:
        requests = data['requests']
        fields(requests, ('A', 'B'))
        result['requests'] = {side: number(requests[side], 0, 8) for side in ('A', 'B')}
    return result


def load(store, slip):
    row = store.db.execute('SELECT data FROM farm_slips WHERE slip=?', (slip,)).fetchone()
    return None if row is None else json.loads(row['data'])


def save(store, record):
    store.db.execute('INSERT OR REPLACE INTO farm_slips VALUES (?,?)', (record['slip'], encode(record)))


def snapshot(store, sim, names):
    for table in SNAPSHOT_TABLES:
        rows = store.db.execute(f'SELECT * FROM {table} WHERE scene IN (?,?)', tuple(names.values())).fetchall()
        for row in rows:
            sim.db.execute(f'INSERT INTO {table} VALUES ({",".join("?" * len(row))})', tuple(row))


def settle_beat(step, names, inflow, requests):
    result_a = step(names['A'], inflow['A'], requests['A'])
    if not result_a['accepted']:
        return None
    downstream = dict(inflow['B'])
    wake = F(result_a['frames']['drive']['torque']) >= WAKE_TORQUE
    if wake:
        downstream['speed'] = str(max(F(downstream['speed']) - WAKE_DROP, F(0)))
    result_b = step(names['B'], downstream, requests['B'])
    if not result_b['accepted']:
        return None
    feeder = F(result_a['frames']['drive']['energy']) + F(result_b['frames']['drive']['energy'])
    return dict(A=result_a, B=result_b, downstream=downstream, wake=wake, feeder=feeder)


def evaluate(store, names, plan, pair):
    with Store(':memory:') as sim:
        sim.init()
        snapshot(store, sim, names)
        versions = {name: sim.scene(name)['version'] for name in names.values()}
        beat = sim.scene(names['A'])['beat']
        feeders = []
        for offset in (1, 2):
            current = beat + offset
            requests = pair if offset == 1 else plan['request2']
            inflow = {side: plan['inflow'][side][str(current)] for side in ('A', 'B')}

            def step(scene, obs, request):
                result = joint.submit(sim, scene, 'step', dict(event_id=f'farm-sim-{current}-{scene}',
                                      version=versions[scene], beat=current, observation=obs, request=request))
                if result['accepted']:
                    versions[scene] = result['version']
                return result

            settled = settle_beat(step, names, inflow, requests)
            if settled is None:
                return None
            feeders.append(settled['feeder'])
        return feeders


def sign(store, raw):
    store.check()
    plan = normalize_sign(raw)
    try:
        with store.transaction():
            names = plan['scenes']
            existing = load(store, plan['slip'])
            if existing is not None:
                if existing['plan'] == plan:
                    return dict(existing['result'])
                raise Rejected('SLIP_CONFLICT')
            rows = {}
            for side in ('A', 'B'):
                row = store.scene(names[side])
                if row is None:
                    raise Rejected('SCENE_NOT_FOUND')
                if row['source'] != 'joint':
                    raise Rejected('SOURCE_MISMATCH')
                rows[side] = row
            beat = rows['A']['beat']
            if rows['B']['beat'] != beat:
                raise Rejected('BEAT_MISMATCH')
            upcoming = {str(beat + 1), str(beat + 2)}
            for side in ('A', 'B'):
                if set(plan['inflow'][side]) != upcoming:
                    raise Rejected('INFLOW_BEAT_MISMATCH')
                for key in upcoming:
                    if 'revision' in store.observation(names[side], int(key)):
                        raise Rejected('OBSERVATION_PRE_RECORDED')
            low, high = F(plan['feeder']['beat1']['min']), F(plan['feeder']['beat1']['max'])
            floor = F(plan['feeder']['beat2']['min'])
            evaluated = []
            for request_a in plan['levels']['A']:
                for request_b in plan['levels']['B']:
                    pair = dict(A=request_a, B=request_b)
                    entry = dict(requests=pair, granted=False)
                    feeders = evaluate(store, names, plan, pair)
                    if feeders is None:
                        entry['reason'] = 'SETTLEMENT_FAILED'
                    else:
                        entry.update(beat1=str(feeders[0]), beat2=str(feeders[1]))
                        if not low <= feeders[0] <= high:
                            entry['reason'] = 'FEEDER_BEAT1_RANGE'
                        elif feeders[1] < floor:
                            entry['reason'] = 'FEEDER_BEAT2_MIN'
                        else:
                            entry['granted'] = True
                    evaluated.append(entry)
            grants = [entry['requests'] for entry in evaluated if entry['granted']]
            if not grants:
                raise Rejected('NO_VIABLE_PAIR')
            result = dict(code='OK', accepted=True, slip=plan['slip'], authorization='PAIR',
                          scenes=names, beat=beat, status='SIGNED',
                          versions={side: rows[side]['version'] for side in ('A', 'B')},
                          grants=grants, evaluated=evaluated)
            record = dict(plan, authorization='PAIR', beat=beat, versions=result['versions'],
                          evaluated=evaluated, status='SIGNED', chosen=None, postings=[],
                          plan=plan, result=result)
            save(store, record)
            return result
    except Rejected as exc:
        return dict(code=str(exc), accepted=False, slip=plan['slip'])


def post(store, raw):
    store.check()
    data = normalize_post(raw)
    try:
        with store.transaction():
            record = load(store, data['slip'])
            if record is None:
                raise Rejected('SLIP_NOT_FOUND')
            stage = dict(SIGNED=1, BEAT1=2).get(record['status'])
            if stage is None or data['beat'] != record['beat'] + stage:
                raise Rejected('SLIP_STATE')
            names = record['scenes']
            if stage == 1:
                if 'requests' not in data:
                    raise Rejected('REQUESTS_REQUIRED')
                pair = data['requests']
                if not any(entry['granted'] and entry['requests'] == pair for entry in record['evaluated']):
                    raise Rejected('PAIR_NOT_AUTHORIZED')
                expected = record['versions']
            else:
                if 'requests' in data:
                    raise Rejected('REQUESTS_FIXED_BY_SLIP')
                pair = record['request2']
                expected = record['postings'][-1]['versions']
            versions = {}
            for side in ('A', 'B'):
                row = store.scene(names[side])
                if row['version'] != expected[side]:
                    raise Rejected('SLIP_STALE')
                versions[names[side]] = row['version']
            current = data['beat']
            inflow = {side: record['inflow'][side][str(current)] for side in ('A', 'B')}
            events = {names[side]: f"{record['slip']}:{names[side]}:{current}" for side in ('A', 'B')}

            def step(scene, obs, request):
                payload = normalize('step', dict(event_id=events[scene], version=versions[scene],
                                    beat=current, observation=obs, request=request), 'joint')
                result = joint.apply_locked(store, scene, 'step', payload, 'joint')
                if result['accepted']:
                    versions[scene] = result['version']
                return result

            settled = settle_beat(step, names, inflow, pair)
            if settled is None:
                raise Rejected('SETTLEMENT_FAILED')
            posting = dict(beat=current, requests=pair, wake=settled['wake'],
                           downstream=settled['downstream'], feeder=str(settled['feeder']),
                           events={side: events[names[side]] for side in ('A', 'B')},
                           versions={side: versions[names[side]] for side in ('A', 'B')})
            record['postings'].append(posting)
            if stage == 1:
                record['chosen'] = pair
                record['status'] = 'BEAT1'
            else:
                record['status'] = 'CLOSED'
            save(store, record)
            return dict(code='OK', accepted=True, slip=record['slip'], beat=current, requests=pair,
                        wake=settled['wake'], downstream=settled['downstream'],
                        feeder=str(settled['feeder']), status=record['status'],
                        scenes=dict(A=settled['A'], B=settled['B']))
    except Rejected as exc:
        return dict(code=str(exc), accepted=False, slip=data['slip'])


def show(store, slip):
    store.check()
    record = load(store, identity(slip))
    if record is None:
        raise Rejected('SLIP_NOT_FOUND')
    return dict(code='OK', accepted=True, **record)
