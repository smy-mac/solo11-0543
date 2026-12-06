"""恒风试验交电核定与凭证核销。

申请给出有理数风速闭区间、两拍各自固定的转矩请求和统一的每拍交电下限。
核定只覆盖健康、对风、正常运行的联合场景：三片桨从零度起步，转速、油温、
轴承温度随申请填写，四条风速观测（期初两条与试验两拍各一条）取同一未知值，
风向为零。凭证冻结核定使用的规则与期初条件；提交申请只核算存证，不替任何
联合场景结算。

核定方式：逐段保留风速、桨距和转矩之间的关系。轨迹中每个量都表示为风速的
有理多项式，分支条件（查表分段、限幅、取小、联锁阈值）用 Sturm 序列在闭区间
上精确判号；含无理拐点的条件用双分支保守覆盖（两个分支都过线才算过线），
含理根的条件先在根处精确切段。反例一律用与联合入口相同的结算函数逐点复核，
回执携带可重现的风速、失败拍和实交量或制动原因；证明不了时回执显示待核。
"""

import json
from fractions import Fraction as F
from math import gcd as _gcd
from math import isqrt, lcm

from . import drive, rotor, yaw
from .exact import InputError, Rejected, digest, encode, rules
from .inputs import fields, identity
from .inputs import initial as normalize_initial
from .exact import number

FORK_BUDGET = 8
MAX_DEPTH = 60
MAX_SEGMENTS = 4000


# ---------------------------------------------------------------- 多项式
# 以风速 w 为变量的有理系数多项式，系数按升幂排列，零多项式为 ()。

def ptrim(p):
    p = list(p)
    while p and p[-1] == 0:
        p.pop()
    return tuple(p)


def pconst(c):
    c = F(c)
    return () if c == 0 else (c,)


VAR = (F(0), F(1))


def padd(p, q):
    n = max(len(p), len(q))
    pad = lambda r: list(r) + [F(0)] * (n - len(r))
    return ptrim([a + b for a, b in zip(pad(p), pad(q))])


def pneg(p):
    return tuple(-c for c in p)


def psub(p, q):
    return padd(p, pneg(q))


def pmul(p, q):
    if not p or not q:
        return ()
    out = [F(0)] * (len(p) + len(q) - 1)
    for i, a in enumerate(p):
        for j, b in enumerate(q):
            out[i + j] += a * b
    return ptrim(out)


def pscale(p, c):
    return ptrim([a * F(c) for a in p])


def pdivc(p, c):
    c = F(c)
    return ptrim([a / c for a in p])


def pder(p):
    return ptrim([i * p[i] for i in range(1, len(p))])


def peval(p, x):
    x = F(x)
    total = F(0)
    for c in reversed(p):
        total = total * x + c
    return total


def pdivmod(p, q):
    p, q = list(p), ptrim(q)
    if not q:
        raise ZeroDivisionError('polynomial division by zero')
    quo = [F(0)] * max(1, len(p) - len(q) + 1)
    while p and len(p) >= len(q):
        k = len(p) - len(q)
        c = p[-1] / q[-1]
        quo[k] = c
        for i in range(len(q)):
            p[k + i] -= c * q[i]
        while p and p[-1] == 0:
            p.pop()
    return ptrim(quo), ptrim(p)


def pgcd(p, q):
    while q:
        p, q = q, pdivmod(p, q)[1]
    return p


def psquarefree(p):
    d = pder(p)
    if not d:
        return p
    return pdivmod(p, pgcd(p, d))[0]


def sturm_sequence(p):
    seq = [p, pder(p)]
    while seq[-1]:
        seq.append(pneg(pdivmod(seq[-2], seq[-1])[1]))
    seq.pop()
    return seq


def variations(seq, x):
    signs = []
    for q in seq:
        v = peval(q, x)
        if v:
            signs.append(1 if v > 0 else -1)
    return sum(1 for a, b in zip(signs, signs[1:]) if a != b)


def count_roots(p, a, b):
    """开区间 (a,b) 内不同实根个数（Sturm 定理，端点根先精确除掉）。"""
    if not p:
        return 0
    sq = psquarefree(p)
    for x in (F(a), F(b)):
        while sq and peval(sq, x) == 0:
            sq = pdivmod(sq, (-x, F(1)))[0]
    if len(sq) <= 1:
        return 0
    seq = sturm_sequence(sq)
    return variations(seq, F(a)) - variations(seq, F(b))


def right_sign(p, a):
    """p 在 a 右侧邻域的符号（零多项式为 0）。"""
    while True:
        if not p:
            return 0
        v = peval(p, a)
        if v:
            return 1 if v > 0 else -1
        p = pder(p)


def left_sign(p, b):
    """p 在 b 左侧邻域的符号。"""
    k = 0
    while True:
        if not p:
            return 0
        v = peval(p, b)
        if v:
            s = 1 if v > 0 else -1
            return s if k % 2 == 0 else -s
        p = pder(p)
        k += 1


def ge_uniform(p, a, b):
    """p 在 [a,b] 上处处 >= 0（允许端点或内部恰好触零）。"""
    if not p:
        return True
    return right_sign(p, a) >= 0 and left_sign(p, b) >= 0 and count_roots(p, a, b) <= 1


def gt_uniform(p, a, b):
    """p 在 [a,b] 上处处 > 0。"""
    if not p:
        return False
    return peval(p, a) > 0 and peval(p, b) > 0 and count_roots(p, a, b) == 0


def ge_false_uniform(p, a, b):
    """p 在 (a,b) 内处处 < 0，端点允许恰好为零。

    端点处的单点空隙由证明器对端点的逐点复核覆盖。
    """
    if not p:
        return False
    ok_a = peval(p, a) < 0 or (peval(p, a) == 0 and right_sign(p, a) < 0)
    ok_b = peval(p, b) < 0 or (peval(p, b) == 0 and left_sign(p, b) < 0)
    return ok_a and ok_b and count_roots(p, a, b) == 0


def decide(poly, strict, a, b):
    """判定条件在 [a,b] 上是否一致成立，返回 True/False/None（不可判）。"""
    if strict:
        if gt_uniform(poly, a, b):
            return True
        if ge_uniform(pneg(poly), a, b):
            return False
        return None
    if ge_uniform(poly, a, b):
        return True
    if gt_uniform(pneg(poly), a, b) or ge_false_uniform(poly, a, b):
        return False
    return None


def divisors(n):
    n = abs(n)
    found = []
    for i in range(1, isqrt(n) + 1):
        if n % i == 0:
            found.append(i)
            if i != n // i:
                found.append(n // i)
    return found


def rational_roots(p):
    """有理根定理枚举全部有理根。"""
    p = list(p)
    while p and p[0] == 0:
        p.pop(0)
    if len(p) <= 1:
        return []
    dens = 1
    for c in p:
        dens = lcm(dens, c.denominator)
    ints = [int(c * dens) for c in p]
    g = 0
    for c in ints:
        g = _gcd(g, c)
    ints = [c // g for c in ints]
    roots = set()
    for num in divisors(ints[0]):
        for den in divisors(ints[-1]):
            for sign in (1, -1):
                r = F(sign * num, den)
                if peval(p, r) == 0:
                    roots.add(r)
    return sorted(roots)


class Stuck(Exception):
    pass


def find_negative_point(q, a, b):
    """在 [a,b] 内找一个 q < 0 的有理点；只有触零（不变号）时返回 None。"""
    lo, hi = F(a), F(b)
    for _ in range(300):
        m = (lo + hi) / 2
        if peval(q, m) < 0:
            return m
        if right_sign(q, lo) < 0:
            hi = m
        elif left_sign(q, hi) < 0:
            lo = m
        else:
            left = count_roots(q, lo, m)
            right = count_roots(q, m, hi)
            if left >= 2:
                hi = m
            elif right >= 2:
                lo = m
            else:
                return None
    raise Stuck('negative region not isolated')


def leaf_check_poly(energy, bound, a, b):
    """证明 energy-bound 在 [a,b] 上 >= 0；否则返回一个使之为负的有理点。"""
    q = psub(energy, pconst(bound))
    if decide(q, False, a, b) is True:
        return None
    if peval(q, a) < 0:
        return F(a)
    if peval(q, b) < 0:
        return F(b)
    return find_negative_point(q, a, b)


# ---------------------------------------------------------------- 逐点轨迹（与联合入口同一套结算函数）

def simulate(config, initial, requests, w):
    """同一未知风速 w 下两拍的逐点轨迹，作为反例复核的真值。"""
    w = F(w)
    blades = [dict(pitch='0', status='READY', generation=0) for _ in range(3)]
    oil = dict(temperature=initial['oil'], pressure=None, pump='READY', cooler='READY',
               pump_generation=0, cooler_generation=0)
    bearing = dict(temperature=initial['bearing'])
    speed = F(initial['speed'])
    mode = 'RUN'
    beats = []
    for beat in (1, 2):
        observations = [dict(beat=n, revision=1, missing=False, speed=str(w), direction='0')
                        for n in range(beat - 2, beat + 1)]
        weather = rotor.window(observations)
        alignment = yaw.calculate(dict(heading='0'), dict(twist='0', locked=False, mode='ALIGN'), '0', False)
        pitch = rotor.calculate(config, blades, weather, alignment['error'], mode)
        interlocks = alignment['reasons'] + pitch['reasons']
        transmission = drive.calculate(config, oil, bearing, pitch['aero'], speed,
                                       requests[beat - 1], mode, interlocks)
        reasons = interlocks + transmission['reasons']
        beats.append(dict(energy=F(transmission['energy']), braking=transmission['braking'],
                          reasons=reasons))
        blades = pitch['blades']
        oil, bearing = transmission['oil'], transmission['bearing']
        speed = transmission['speed']
        if reasons:
            mode = 'BRAKED'
    return beats


# ---------------------------------------------------------------- 符号轨迹（逐段保留风速、桨距和转矩关系）

class Fork(Exception):
    def __init__(self, key, poly, strict):
        super().__init__('undecidable condition')
        self.key, self.poly, self.strict = key, poly, strict


class Undecidable(Exception):
    def __init__(self, poly, strict):
        super().__init__('undecidable beyond fork budget')
        self.poly, self.strict = poly, strict


def sym_lookup(nodes_raw, x, branch):
    nodes = [(F(a), F(b)) for a, b in nodes_raw]
    if branch(psub(pconst(nodes[0][0]), x)):
        return pconst(nodes[0][1])
    for (a, y), (b, z) in zip(nodes, nodes[1:]):
        if branch(psub(pconst(b), x)):
            return padd(pconst(y), pdivc(pmul(psub(x, pconst(a)), pconst(z - y)), F(b - a)))
    return pconst(nodes[-1][1])


def sym_clip(v, lo, hi, branch):
    if branch(psub(v, pconst(hi))):
        return pconst(hi)
    if branch(psub(pconst(lo), v)):
        return pconst(lo)
    return v


def sym_min(x, y, branch):
    return y if branch(psub(x, y)) else x


def sym_max(x, y, branch):
    return x if branch(psub(x, y)) else y


def sym_drive(config, oil_t, bear_t, aero, speed_old, request, upstream, branch):
    viscosity = sym_lookup(config['viscosity'], oil_t, branch)
    pressure = pscale(viscosity, 2)
    low = branch(psub(pconst(F(3)), pressure), strict=True)
    cooling = pconst(F(0) if low else F(2))
    candidate = request
    for cap in (aero, sym_lookup(config['torque'], oil_t, branch),
                sym_lookup(config['torque'], bear_t, branch), pconst(F(8))):
        candidate = sym_min(candidate, cap, branch)

    def heat(torque):
        oil_c = sym_clip(psub(padd(oil_t, pdivc(torque, 4)), cooling), F(20), F(80), branch)
        extra = pconst(F(4) if low else F(0))
        bear_c = sym_clip(padd(padd(pdivc(padd(bear_t, oil_t), 2), pdivc(torque, 4)), extra),
                          F(20), F(80), branch)
        return oil_c, bear_c

    pred_oil, pred_bearing = heat(candidate)
    hottest = sym_max(sym_max(oil_t, bear_t, branch), sym_max(pred_oil, pred_bearing, branch), branch)
    hot = branch(psub(hottest, pconst(F(60))))
    braking = upstream or low or hot
    delivered = pconst(F(0)) if braking else candidate
    new_oil, new_bearing = heat(delivered)
    drag = pconst(F(8) if braking else F(0))
    speed = sym_clip(psub(padd(speed_old, pdivc(psub(aero, delivered), 8)), drag), F(0), F(4), branch)
    return dict(delivered=delivered, braking=braking, oil=new_oil, bearing=new_bearing,
                speed=speed, energy=pmul(delivered, speed))


def sym_trajectory(config, initial, requests, branch):
    gust = branch(psub(VAR, pconst(F(14))))
    target1 = pconst(F(30)) if gust else sym_lookup(config['pitch'], VAR, branch)
    pitch1 = sym_clip(target1, F(-10), F(10), branch)
    coeff1 = sym_lookup(config['blade'], pitch1, branch)
    aero1 = pmul(sym_lookup(config['aero'], VAR, branch), coeff1)
    first = sym_drive(config, pconst(F(initial['oil'])), pconst(F(initial['bearing'])), aero1,
                      pconst(F(initial['speed'])), pconst(F(requests[0])), gust, branch)
    if first['braking']:
        return dict(energy=(pconst(F(0)), pconst(F(0))), braking=(True, True))
    target2 = sym_lookup(config['pitch'], VAR, branch)
    pitch2 = padd(pitch1, sym_clip(psub(target2, pitch1), F(-10), F(10), branch))
    coeff2 = sym_lookup(config['blade'], pitch2, branch)
    aero2 = pmul(sym_lookup(config['aero'], VAR, branch), coeff2)
    second = sym_drive(config, first['oil'], first['bearing'], aero2, first['speed'],
                       pconst(F(requests[1])), False, branch)
    return dict(energy=(first['energy'], second['energy']), braking=(False, second['braking']))


def symbolic_leaves(config, initial, requests, a, b):
    """[a,b] 上的符号轨迹叶集合：可判条件精确判定，不可判条件双分支保守覆盖。"""
    leaves = []

    def run(forced):
        counter = [0]

        def branch(poly, strict=False):
            key = counter[0]
            counter[0] += 1
            for k, _, _, value in forced:
                if k == key:
                    return value
            decision = decide(poly, strict, a, b)
            if decision is None:
                if len(forced) >= FORK_BUDGET:
                    raise Undecidable(poly, strict)
                raise Fork(key, poly, strict)
            return decision

        try:
            leaf = sym_trajectory(config, initial, requests, branch)
        except Fork as exc:
            run(forced + [(exc.key, exc.poly, exc.strict, True)])
            run(forced + [(exc.key, exc.poly, exc.strict, False)])
            return
        leaf['forced'] = [(poly, strict, value) for _, poly, strict, value in forced]
        leaves.append(leaf)

    run([])
    return leaves


# ---------------------------------------------------------------- 核定器

class Certifier:
    def __init__(self, config, initial, requests, bound):
        self.config = config
        self.initial = initial
        self.requests = requests
        self.bound = bound
        self.cache = {}
        self.refuted = []
        self.pending = False
        self.segments = 0

    def concrete(self, w):
        if w not in self.cache:
            self.cache[w] = simulate(self.config, self.initial, self.requests, w)
        return self.cache[w]

    def failing_beat(self, beats):
        for index, beat in enumerate(beats):
            if beat['braking'] or beat['energy'] < self.bound:
                return index + 1
        return None

    def run(self, lo, hi):
        self.prove(F(lo), F(hi), 0)
        if self.refuted:
            first = [r for r in self.refuted if r[0] == 1]
            pool, beat = (first, 1) if first else (self.refuted, 2)
            _, w, beats = min(pool, key=lambda r: (r[2][beat - 1]['energy'], r[1]))
            failed = beats[beat - 1]
            if failed['braking']:
                evidence = dict(wind=str(w), beat=beat, braking=True, reasons=failed['reasons'])
            else:
                evidence = dict(wind=str(w), beat=beat, delivered=str(failed['energy']))
            return 'REFUTED', evidence
        if self.pending:
            return 'PENDING', dict(method='piecewise-exact',
                                   detail='proof inconclusive; narrow the interval or adjust the bound')
        return 'ISSUED', dict(method='piecewise-exact')

    def prove(self, a, b, depth):
        self.segments += 1
        if self.segments > MAX_SEGMENTS:
            self.pending = True
            return
        for w in {a, b}:
            beats = self.concrete(w)
            failed = self.failing_beat(beats)
            if failed:
                self.refuted.append((failed, w, beats))
        if a == b:
            return
        try:
            leaves = symbolic_leaves(self.config, self.initial, self.requests, a, b)
        except Undecidable as exc:
            self.split(a, b, depth, exc.poly)
            return
        try:
            for leaf in leaves:
                outcome = self.check_leaf(leaf, a, b)
                if outcome is None:
                    continue
                if outcome[0] == 'refuted':
                    self.refuted.append(outcome[1:])
                else:
                    self.split(a, b, depth, outcome[1])
                    return
        except Stuck:
            self.pending = True

    def split(self, a, b, depth, poly):
        if depth >= MAX_DEPTH:
            self.pending = True
            return
        cuts = [r for r in rational_roots(poly) if a < r < b]
        cut = cuts[0] if cuts else (a + b) / 2
        self.prove(a, cut, depth + 1)
        self.prove(cut, b, depth + 1)

    def check_leaf(self, leaf, a, b):
        for beat in (1, 2):
            if leaf['braking'][beat - 1]:
                w = (a + b) / 2
                beats = self.concrete(w)
                failed = self.failing_beat(beats)
                if failed:
                    return ('refuted', failed, w, beats)
                return ('spurious', self.culprit(leaf, w))
            witness = leaf_check_poly(leaf['energy'][beat - 1], self.bound, a, b)
            if witness is not None:
                beats = self.concrete(witness)
                failed = self.failing_beat(beats)
                if failed:
                    return ('refuted', failed, witness, beats)
                return ('spurious', self.culprit(leaf, witness))
        return None

    def culprit(self, leaf, w):
        for poly, strict, value in leaf['forced']:
            actual = peval(poly, w) > 0 if strict else peval(poly, w) >= 0
            if actual != value:
                return poly
        return leaf['energy'][0]


def certify(config, initial, requests, bound, lo, hi):
    return Certifier(config, initial, requests, F(bound)).run(lo, hi)


# ---------------------------------------------------------------- 申请、凭证与核销

SCHEMA = '''CREATE TABLE IF NOT EXISTS ratings (
    application TEXT PRIMARY KEY, payload TEXT NOT NULL, config TEXT NOT NULL,
    config_digest TEXT NOT NULL, initial TEXT NOT NULL, verdict TEXT NOT NULL,
    evidence TEXT NOT NULL)'''


def ensure(store):
    store.db.execute(SCHEMA)
    for op in ('update', 'delete'):
        store.db.execute(f'''CREATE TRIGGER IF NOT EXISTS ratings_no_{op} BEFORE {op.upper()}
            ON ratings BEGIN SELECT RAISE(ABORT,'immutable fact'); END''')


def normalize_application(raw):
    fields(raw, ('application', 'interval', 'requests', 'bound'), ('initial',))
    app = identity(raw['application'])
    interval = raw['interval']
    if not isinstance(interval, list) or len(interval) != 2:
        raise InputError('interval must be [lo, hi]')
    lo, hi = number(interval[0], 0, 25), number(interval[1], 0, 25)
    if F(lo) > F(hi):
        raise InputError('interval lower bound above upper bound')
    reqs = raw['requests']
    if not isinstance(reqs, list) or len(reqs) != 2:
        raise InputError('two torque requests required')
    requests = [number(r, 0, 8) for r in reqs]
    bound = number(raw['bound'], 0, 32)
    extra = raw.get('initial', {})
    fields(extra, optional=('speed', 'oil', 'bearing'))
    initial = dict(speed=number(extra.get('speed', 2), 0, 4),
                   oil=number(extra.get('oil', 40), 20, 80),
                   bearing=number(extra.get('bearing', 40), 20, 80))
    return dict(application=app, interval=[lo, hi], requests=requests, bound=bound, initial=initial)


def receipt(row, accepted=True):
    return dict(code='OK', accepted=accepted, application=row['application'],
                verdict=row['verdict'], usable=row['verdict'] == 'ISSUED',
                evidence=json.loads(row['evidence']), config_digest=row['config_digest'],
                initial=json.loads(row['initial']))


def apply(store, raw):
    """提交核定申请：只核算和存证，不替任何联合场景结算。"""
    store.check()
    app = normalize_application(raw)
    with store.transaction():
        ensure(store)
        payload = encode(app)
        row = store.db.execute('SELECT * FROM ratings WHERE application=?',
                               (app['application'],)).fetchone()
        if row is not None:
            if row['payload'] != payload:
                return dict(code='APPLICATION_CONFLICT', accepted=False,
                            application=app['application'])
            return receipt(row)
        config = rules()
        frozen = normalize_initial(dict(speed=app['initial']['speed'], oil=app['initial']['oil'],
                                        bearing=app['initial']['bearing']))
        frozen.pop('history')
        initial = dict(speed=frozen['speed'], oil=frozen['oil'], bearing=frozen['bearing'])
        verdict, evidence = certify(config, initial, app['requests'], F(app['bound']),
                                    F(app['interval'][0]), F(app['interval'][1]))
        row = dict(application=app['application'], payload=payload, config=encode(config),
                   config_digest=digest(config), initial=encode(frozen), verdict=verdict,
                   evidence=encode(evidence))
        store.db.execute('INSERT INTO ratings VALUES (?,?,?,?,?,?,?)',
                         (row['application'], payload, row['config'], row['config_digest'],
                          row['initial'], verdict, row['evidence']))
        return receipt(row)


def fetch(store, application):
    row = store.db.execute('SELECT * FROM ratings WHERE application=?', (application,)).fetchone()
    if row is None:
        raise Rejected('VOUCHER_NOT_FOUND')
    return row


def show(store, application):
    store.check()
    ensure(store)
    row = fetch(store, application)
    result = receipt(row)
    result.update(payload=json.loads(row['payload']))
    return result


def redeem(store, application, scene):
    """按联合账真正采信的观测和已结算的实绩核销凭证。"""
    store.check()
    ensure(store)
    voucher = fetch(store, application)
    row = store.scene(scene)
    if row is None or row['source'] != 'joint':
        raise Rejected('SCENE_NOT_FOUND')
    payload = json.loads(voucher['payload'])
    verdict = voucher['verdict']
    result = dict(code='OK', application=application, scene=scene, verdict=verdict,
                  usable=verdict == 'ISSUED', redeemable=False)
    if verdict != 'ISSUED':
        result.update(status='VOUCHER_NOT_ISSUED', reasons=['VOUCHER_NOT_ISSUED'])
        return result
    if row['config_digest'] != voucher['config_digest']:
        result.update(status='RULES_MISMATCH', reasons=['RULES_MISMATCH'])
        return result
    frozen = json.loads(voucher['initial'])
    scene_initial = json.loads(row['initial'])
    mismatched = sorted(k for k in frozen if scene_initial.get(k) != frozen[k])
    if mismatched:
        result.update(status='INITIAL_MISMATCH', reasons=['INITIAL_MISMATCH'],
                      mismatched=mismatched)
        return result
    lo, hi = F(payload['interval'][0]), F(payload['interval'][1])
    bound = F(payload['bound'])
    requests = payload['requests']
    beats = {}
    winds = {}
    problems = []
    incomplete = False
    for k in (1, 2):
        rotor_frame = store.get('rotor_frames', scene, 'beat', k)
        drive_frame = store.get('drive_frames', scene, 'beat', k)
        if rotor_frame is None or drive_frame is None:
            beats[str(k)] = dict(status='missing', problems=['BEAT_MISSING'])
            incomplete = True
            continue
        for ob in rotor_frame['window']['observations']:
            winds.setdefault(ob['beat'], ob)
        adopted = rotor_frame['window']['observations'][-1]
        issues = []
        if F(drive_frame['limits']['request']) != F(requests[k - 1]):
            issues.append('REQUEST_MISMATCH')
        if drive_frame['braking'] or drive_frame['interlocks']:
            issues.append('BRAKING')
        if F(drive_frame['energy']) < bound:
            issues.append('SHORT_DELIVERY')
        if adopted.get('missing', True):
            issues.append('WIND_MISSING')
            wind = None
        else:
            wind = F(adopted['speed'])
            if F(adopted['direction']) != 0:
                issues.append('WIND_DIRECTION')
            elif not lo <= wind <= hi:
                issues.append('WIND_OUTSIDE_INTERVAL')
        beats[str(k)] = dict(status='failed' if issues else 'checked', problems=issues,
                             energy=drive_frame['energy'], request=drive_frame['limits']['request'],
                             braking=bool(drive_frame['braking'] or drive_frame['interlocks']),
                             wind=None if adopted.get('missing', True) else adopted['speed'])
        problems.extend(issues)
    constant = None
    sequence = [winds.get(n) for n in (-1, 0, 1, 2)]
    if any(ob is None or ob.get('missing', True) for ob in sequence):
        if not incomplete:
            problems.append('WIND_MISSING')
    else:
        if any(F(ob['direction']) != 0 for ob in sequence):
            problems.append('WIND_DIRECTION')
        speeds = {F(ob['speed']) for ob in sequence}
        if len(speeds) != 1:
            problems.append('WIND_NOT_CONSTANT')
        else:
            constant = speeds.pop()
            if not lo <= constant <= hi:
                problems.append('WIND_OUTSIDE_INTERVAL')
    reasons = sorted(set(problems))
    if incomplete:
        status = 'INCOMPLETE'
        reasons = sorted(set(reasons + ['BEAT_MISSING']))
    elif reasons:
        status = 'NOT_REDEEMABLE'
    else:
        status = 'REDEEMABLE'
    result.update(status=status, redeemable=status == 'REDEEMABLE', reasons=reasons,
                  constant_wind=None if constant is None else str(constant), beats=beats)
    return result
