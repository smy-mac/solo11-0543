from .exact import InputError, number


def fields(obj, required=(), optional=()):
    if not isinstance(obj, dict) or set(required)-obj.keys() or obj.keys()-set(required)-set(optional):
        raise InputError(f'expected keys {required}, optional {optional}')


def integer(value, minimum=0):
    if type(value) is not int or value < minimum or value >= 2**63:
        raise InputError('invalid integer')
    return value


def identity(value):
    if not isinstance(value, str) or not value.strip():
        raise InputError('invalid identity')
    return value


def flag(value):
    if type(value) is not bool:
        raise InputError('expected boolean')
    return value


def direction(value):
    return number(value, 0, 360, True)


def observation(obj):
    if obj == {'missing': True} and obj['missing'] is True:
        return {'missing': True}
    fields(obj, ('speed', 'direction'))
    return dict(missing=False, speed=number(obj['speed'], 0, 25), direction=direction(obj['direction']))


def initial(obj):
    defaults = dict(pitches=[0,0,0], heading=0, twist=0, speed=2, oil=40, bearing=40,
                    history={}, mode='RUN', locked=False, jammed=[], pump_failed=False, cooler_failed=False)
    fields(obj, optional=tuple(defaults))
    result = defaults | obj
    for key, lo, hi in [('twist',-30,30),('speed',0,4),('oil',20,80),('bearing',20,80)]:
        result[key] = number(result[key], lo, hi)
    result['heading'] = direction(result['heading'])
    pitches = result['pitches']
    if not isinstance(pitches, list) or len(pitches) != 3:
        raise InputError('three pitch values required')
    result['pitches'] = [number(x,0,30) for x in pitches]
    fields(result['history'], optional=('-1','0'))
    result['history'] = {k: observation(v) for k,v in result['history'].items()}
    for key in ('locked','pump_failed','cooler_failed'):
        flag(result[key])
    jams = result['jammed']
    if not isinstance(jams,list) or any(type(x) is not int or x not in (1,2,3) for x in jams) or len(jams)!=len(set(jams)):
        raise InputError('invalid jammed blade list')
    result['jammed'] = sorted(jams)
    if result['mode'] not in ('RUN','BRAKED'):
        raise InputError('initial mode must be RUN or BRAKED')
    return result


def support_request(obj):
    fields(obj, ('baseline_requests','support_request','min_extra_energy',
                 'payback_requests','payback_shortfall_limit','weather'))
    if not isinstance(obj['baseline_requests'], list) or not obj['baseline_requests']:
        raise InputError('baseline_requests must be a non-empty array')
    horizon = len(obj['baseline_requests'])
    if not isinstance(obj['payback_requests'], list) or len(obj['payback_requests']) != horizon-1:
        raise InputError('payback_requests must cover every payback beat')
    if not isinstance(obj['weather'], list) or len(obj['weather']) != horizon:
        raise InputError('weather must cover every application beat')
    result = dict(
        baseline_requests=[number(x, 0, 8) for x in obj['baseline_requests']],
        support_request=number(obj['support_request'], 0, 8),
        min_extra_energy=number(obj['min_extra_energy'], 0, 64),
        payback_requests=[[number(x, 0, 8) for x in slot]
                          if isinstance(slot, list) and slot else (_ for _ in ()).throw(
                              InputError('each payback slot must be a non-empty array'))
                          for slot in obj['payback_requests']],
        payback_shortfall_limit=number(obj['payback_shortfall_limit'], 0, 64),
        weather=[observation(w) for w in obj['weather']])
    return result


def normalize(action, data, source='joint'):
    required = {
        'create': ('initial',), 'observe': ('beat','observation'),
        'service': ('component','operation'), 'step': ('beat',),
        'support': ('beat','application')
    }[action]
    bench = {'rotor': ('yaw_error','brake'), 'yaw': ('direction','mode'),
             'drive': ('aero','speed','mode')}.get(source, ())
    optional = {
        'create': (), 'observe': (), 'service': ('generation',),
        'step': ('observation','observation_ref','request','stop','restart','incident','unwind') + bench,
        'support': ('observation','observation_ref')
    }[action]
    fields(data, ('event_id','version')+required, optional)
    result = dict(event_id=identity(data['event_id']), version=integer(data['version']))
    if action == 'create':
        result['initial'] = initial(data['initial'])
    if action in ('step','observe','support'):
        result['beat'] = integer(data['beat'],1)
        if 'observation' in data:
            result['observation'] = observation(data['observation'])
    if action == 'support':
        result['application'] = support_request(data['application'])
        if 'observation_ref' in data:
            if 'observation' in data:
                raise InputError('observation and reference are mutually exclusive')
            result['observation_ref'] = identity(data['observation_ref'])
    if action == 'service':
        component, operation = data['component'], data['operation']
        if component not in ('blade1','blade2','blade3','pump','cooler') or operation not in ('fault','repair'):
            raise InputError('invalid service')
        if ('generation' in data) != (operation == 'repair'):
            raise InputError('repair requires generation')
        result.update(component=component, operation=operation)
        if operation == 'repair':
            result['generation'] = integer(data['generation'],1)
    if action == 'step':
        if 'observation_ref' in data:
            if 'observation' in data:
                raise InputError('observation and reference are mutually exclusive')
            result['observation_ref'] = identity(data['observation_ref'])
        result['request'] = number(data.get('request',8),0,8)
        for key in ('stop','restart','unwind'):
            result[key] = flag(data.get(key,False))
        if result['stop'] and result['restart'] or ('incident' in data) != result['restart']:
            raise InputError('invalid restart/stop combination or incident generation')
        if result['restart']:
            result['incident'] = integer(data['incident'],1)
        if source != 'joint' and result['restart']:
            raise InputError('restart requires a joint scene')
        if source == 'rotor':
            result['yaw_error'] = number(data.get('yaw_error',0),0,180)
            result['brake'] = flag(data.get('brake',False))
        if source in ('yaw','drive'):
            result['mode'] = data.get('mode','RUN')
            if result['mode'] not in ('RUN','LIMITED','BRAKED'):
                raise InputError('invalid synthetic mode')
        if source == 'yaw':
            value = data.get('direction')
            result['direction'] = None if value is None else direction(value)
        if source == 'drive':
            result['aero'] = number(data.get('aero',0),0,32)
            result['speed'] = number(data.get('speed',2),0,4)
    return result
