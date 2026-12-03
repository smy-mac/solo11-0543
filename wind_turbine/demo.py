import json
from pathlib import Path

from .exact import InputError
from .inputs import fields, normalize
from .joint import submit

FIXTURES = Path(__file__).resolve().parents[1]/'fixtures'


def obs(speed=8, direction=0):
    return dict(speed=speed,direction=direction)


def bench(store, source, fixture):
    fields(fixture, ('scene','create','events'))
    events = fixture['events']
    if not isinstance(events,list):
        raise InputError('events must be an array')
    prepared = []
    normalize('create',fixture['create'],source)
    for event in events:
        fields(event,('action','input'))
        if event['action'] not in ('step','service','observe'):
            raise InputError('invalid bench action')
        normalize(event['action'],event['input'],source)
        prepared.append((event['action'],event['input']))
    results = []
    for action, data in [('create',fixture['create']),*prepared]:
        result = submit(store,fixture['scene'],action,data,source)
        results.append(result)
        if not result['accepted']:
            break
    return results


def joint_case(store, name, kind, failed, execute=submit):
    results = []
    version = 0

    def send(action, event, **data):
        nonlocal version
        result = execute(store,name,action,dict(event_id=event,version=version,**data))
        results.append(result)
        if result['accepted']:
            version = result['version']
        return result

    speed = 12 if kind == 'pitch' else 8
    initial = dict(history={'-1':obs(speed),'0':obs(speed)})
    if kind == 'yaw':
        initial['twist'] = 25 if failed else 20
    send('create','opening',initial=initial)
    component = {'pitch':'blade3','pump':'pump'}.get(kind)
    if failed and component:
        send('service','fault',component=component,operation='fault')
    send('step','beat-1',beat=1,observation=obs(speed,10 if kind=='yaw' else 0))
    if failed:
        if component:
            send('service','stale-repair',component=component,operation='repair',generation=2)
            send('service','repair',component=component,operation='repair',generation=1)
        for beat in range(2,7):
            extra = {}
            if beat == 2 and kind == 'yaw':
                extra['unwind'] = True
            if beat == 5 or beat == 4 and kind == 'pitch':
                extra.update(restart=True,incident=1)
            send('step',f'beat-{beat}',beat=beat,observation=obs(),**extra)
    return results


def run(store):
    benches = {}
    for subsystem in ('rotor','yaw','drive'):
        for case in ('normal','failure'):
            key = f'{subsystem}-{case}'
            benches[key] = bench(store,subsystem,json.loads((FIXTURES/(key+'.json')).read_text()))
    joined = {f'joint-{kind}-{case}': joint_case(store,f'joint-{kind}-{case}',kind,case=='failure')
              for kind in ('pitch','yaw','pump') for case in ('normal','failure')}
    expected = {'STALE_FAULT_GENERATION'}
    errors = [r for rows in [*benches.values(),*joined.values()] for r in rows if not r['accepted'] and r['code'] not in expected]
    return dict(code='DEMO_REJECTED' if errors else 'OK',bench=benches,joint=joined,errors=errors)
