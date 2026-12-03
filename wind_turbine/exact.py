import hashlib
import json
import re
from fractions import Fraction
from pathlib import Path


class InputError(ValueError):
    pass


class Rejected(Exception):
    pass


def number(x, lo, hi, exclusive=False):
    if type(x) is not int and (not isinstance(x, str) or not re.fullmatch(r'[+-]?(?:\d+(?:\.\d+)?|\d+/\d+)', x)):
        raise InputError('expected an integer or exact numeric string')
    try:
        value = Fraction(x)
    except (ValueError, ZeroDivisionError) as exc:
        raise InputError('invalid fraction') from exc
    if not lo <= value <= hi or exclusive and value == hi:
        raise InputError(f'number outside domain {lo}..{hi}')
    return str(value)


def encode(obj):
    return json.dumps(obj, default=str, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(obj):
    return hashlib.sha256(encode(obj).encode()).hexdigest()


def rules():
    return json.loads(Path(__file__).with_name('rules.json').read_text())


def clip(x, a, b):
    return min(b, max(a, x))


def lookup(config, key, x):
    nodes = [(Fraction(a), Fraction(b)) for a, b in config[key]]
    if x <= nodes[0][0]:
        return nodes[0][1]
    for (a, y), (b, z) in zip(nodes, nodes[1:]):
        if x <= b:
            return y + (x-a)*(z-y)/(b-a)
    return nodes[-1][1]
