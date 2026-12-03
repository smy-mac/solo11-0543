from fractions import Fraction as F

from .exact import clip, lookup


def window(observations):
    gaps = [dict(beat=o['beat'], reason='ABSENT' if 'revision' not in o else 'MISSING')
            for o in observations if o.get('missing', True)]
    if gaps:
        return dict(observations=observations, gaps=gaps, mean=None, peak=None, reasons=['WIND_GAP'])
    speeds = [F(o['speed']) for o in observations]
    return dict(observations=observations, gaps=[], mean=sum(speeds)/3, peak=max(speeds),
                reasons=['GUST'] if max(speeds) >= 14 else [])


def calculate(config, blades, weather, error, mode):
    mean = weather['mean']
    reasons = list(weather['reasons'])
    target = 30 if mode == 'BRAKED' or reasons else lookup(config, 'pitch', mean)
    moved = [dict(blade, pitch=F(blade['pitch']) + clip(target-F(blade['pitch']), -10, 10))
             if blade['status'] == 'READY' else dict(blade) for blade in blades]
    angles = [F(b['pitch']) for b in moved]
    spread = max(angles)-min(angles)
    if any(b['status'] == 'JAMMED' for b in moved):
        reasons.append('PITCH_JAM')
    if spread > 8:
        reasons.append('PITCH_SPREAD')
    base = 0 if mean is None else lookup(config, 'aero', mean)
    coefficient = sum(lookup(config, 'blade', a) for a in angles)/3
    alignment = 0 if error is None else lookup(config, 'yaw', F(error))
    return dict(window=weather, target=F(target), blades=moved, spread=spread, base_torque=F(base),
                blade_coefficient=coefficient, yaw_coefficient=F(alignment), aero=base*coefficient*alignment,
                error=error, reasons=reasons)


def speed(old, aero, torque, braking):
    return F(clip(F(old)+(F(aero)-F(torque)-(64 if braking else 0))/8, 0, 4))
