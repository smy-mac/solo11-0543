from fractions import Fraction as F

from .exact import Rejected, clip


def wrap(angle):
    return (angle+180) % 360-180


def validate_unwind(cable, mode, requested):
    if requested and (mode != 'BRAKED' or not cable['locked']):
        raise Rejected('UNWIND_NOT_ALLOWED')


def calculate(position, cable, direction, unwind):
    heading, twist = F(position['heading']), F(cable['twist'])
    locked = cable['locked']
    moving = unwind or cable['mode'] == 'UNWIND'
    requested = F(0)
    blocked = False
    if moving:
        requested = -clip(twist, -10, 10)
    elif direction is not None and not locked:
        requested = clip(wrap(F(direction)-heading), -10, 10)
        blocked = abs(twist+requested) > 30
    actual = F(0) if blocked else requested
    new_heading, new_twist = (heading+actual) % 360, twist+actual
    locked = (locked or blocked) and not (moving and abs(new_twist) <= 15)
    return frame(heading, twist, requested, actual, new_heading, new_twist, direction,
                 blocked, moving, locked)


def command(position, cable, direction, displacement):
    """工单试算获准的有符号位移；仍受每拍 10° 与绝对扭角 30° 边界约束。"""
    heading, twist = F(position['heading']), F(cable['twist'])
    requested = F(displacement)
    blocked = abs(twist+requested) > 30
    actual = F(0) if blocked else requested
    new_heading, new_twist = (heading+actual) % 360, twist+actual
    locked = cable['locked'] or blocked
    return frame(heading, twist, requested, actual, new_heading, new_twist, direction,
                 blocked, False, locked)


def frame(heading, twist, requested, actual, new_heading, new_twist, direction, blocked, moving, locked):
    return dict(position={'heading': new_heading}, cable={'twist': new_twist, 'locked': locked,
                'mode': 'UNWIND' if moving and locked else 'ALIGN'}, requested=F(requested), actual=F(actual),
                candidate_twist=twist+requested, error=None if direction is None else abs(wrap(F(direction)-new_heading)),
                direction=direction, blocked=blocked, unwinding=moving, reasons=['CABLE_LOCK'] if locked else [])
