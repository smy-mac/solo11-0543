from fractions import Fraction as F

from .exact import clip, lookup
from .rotor import speed


def calculate(config, oil, bearing, aero, old_speed, request, mode, interlocks):
    temperature, bearing_temp = F(oil['temperature']), F(bearing['temperature'])
    viscosity = lookup(config, 'viscosity', temperature)
    pressure = 2*viscosity if oil['pump'] == 'READY' else F(0)
    low = pressure < 3
    cooling = F(2 if oil['cooler'] == 'READY' and not low else 0)
    limits = dict(request=F(request), aero=F(aero), oil=lookup(config, 'torque', temperature),
                  bearing=lookup(config, 'torque', bearing_temp), mode=F({'RUN': 8, 'LIMITED': 4, 'BRAKED': 0}[mode]))
    candidate = min(limits.values())

    def heat(torque):
        return (F(clip(temperature+torque/4-cooling, 20, 80)),
                F(clip((bearing_temp+temperature)/2+torque/4+(4 if low else 0), 20, 80)))

    predicted = heat(candidate)
    reasons = ['LOW_PRESSURE'] if low else []
    if max(temperature, bearing_temp, *predicted) >= 60:
        reasons.append('HOT')
    braking = bool(reasons or interlocks or mode == 'BRAKED')
    delivered = F(0) if braking else candidate
    new_oil, new_bearing = heat(delivered)
    velocity = speed(old_speed, aero, delivered, braking)
    return dict(aero=F(aero), old_speed=F(old_speed), brake_torque=F(64 if braking else 0), oil=dict(oil, temperature=new_oil, pressure=pressure), bearing=dict(bearing, temperature=new_bearing),
                viscosity=viscosity, pressure=pressure, pressure_cause=('PUMP_FAILED' if oil['pump'] == 'FAILED'
                else 'LOW_VISCOSITY' if low else None), cooling=cooling, cooler_failed=oil['cooler']=='FAILED',
                candidate_torque=candidate, candidate_temperatures=predicted, old_temperatures=[temperature, bearing_temp],
                limits=limits, limiting=[key for key, value in limits.items() if value == candidate], torque=delivered,
                speed=velocity, power=delivered*velocity, energy=delivered*velocity, braking=braking, reasons=reasons)
