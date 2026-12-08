# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Model-space 2D ASCII DXF import. All output coordinates are WCS millimetres."""
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
import codecs
import hashlib
import math
from pathlib import Path
import re
from uuid import uuid4

from curve_geometry import arc_at, arc_geometry, cubic_at, split_cubic
from curve_path import (EPS, MAX_BULGE, MAX_SAMPLES, checked_points, ends, flatten,
                        from_polyline, reverse_curve)
from dxf_records import num, records, val
from punch_program import checkpoint

TOLERANCE = .02
UNITS = {
    1: ('дюймы', 25.4), 2: ('футы', 304.8), 3: ('мили', 1609344.),
    4: ('миллиметры', 1.), 5: ('сантиметры', 10.), 6: ('метры', 1000.),
    7: ('километры', 1e6), 8: ('микродюймы', .0000254), 9: ('милы', .0254),
    10: ('ярды', 914.4), 11: ('ангстремы', 1e-7), 12: ('нанометры', 1e-6),
    13: ('микроны', .001), 14: ('дециметры', 100.), 15: ('декаметры', 1e4),
    16: ('гектометры', 1e5), 17: ('гигаметры', 1e12), 18: ('а.е.', 149597870700000.),
    19: ('световые годы', 9.4607304725808e18), 20: ('парсеки', 3.085677581491367e19),
    21: ('геодезические футы США', 1200000 / 3937), 22: ('геодезические дюймы США', 100000 / 3937),
    23: ('геодезические ярды США', 3600000 / 3937), 24: ('геодезические мили США', 6336000000 / 3937),
}
SUPPORTED = {'LINE', 'LWPOLYLINE', 'POLYLINE', 'ARC', 'CIRCLE', 'SPLINE'}


class Unsupported(ValueError):
    pass


@dataclass
class Drawing:
    file: Path
    digest: str
    units: int | None
    entities: list
    blocks: dict


@dataclass
class Preview:
    document: dict | None
    bounds: tuple | None
    imported: Counter
    skipped: Counter
    approximated: Counter
    drafts: int


def decode(data):
    if data.startswith(b'AutoCAD Binary DXF'):
        raise ValueError('Сохраните файл как текстовый (ASCII) DXF.')
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        page = re.search(rb'\$DWGCODEPAGE\s*\r?\n\s*3\s*\r?\n\s*ANSI_(\d+)', data)
        encoding = 'cp' + page[1].decode('ascii') if page else 'cp1251'
        try:
            return data.decode(codecs.lookup(encoding).name)
        except (LookupError, UnicodeDecodeError) as exc:
            raise ValueError('Не удалось прочитать кодировку DXF.') from exc


def read_drawing(path, cancel=None):
    file = Path(path)
    if file.stat().st_size > 64 * 1024 * 1024:
        raise ValueError('DXF больше 64 МиБ.')
    data = file.read_bytes()
    checkpoint(cancel)
    items = records(decode(data))
    section = block = units = None
    eof = model = False
    entities, blocks = [], {}
    for index, (kind, tags) in enumerate(items):
        if index % 256 == 0:
            checkpoint(cancel)
        if eof:
            raise ValueError('Найдены записи после EOF.')
        if kind == 'SECTION' and section is None:
            section = val(tags, 2)
            if not section:
                raise ValueError('В DXF отсутствует имя секции.')
            if section == 'HEADER':
                hints = [tags[i + 1][1] for i, tag in enumerate(tags[:-1])
                         if tag == (9, '$INSUNITS') and tags[i + 1][0] == 70]
                units = int(hints[0]) if len(set(hints)) == 1 else None
            model |= section == 'ENTITIES'
        elif kind == 'ENDSEC' and section is not None and block is None:
            section = None
        elif kind == 'EOF' and section is None:
            eof = True
        elif kind in ('SECTION', 'ENDSEC', 'EOF') or section is None:
            raise ValueError('Нарушена структура секций DXF.')
        elif section == 'ENTITIES':
            entities.append((kind, tags))
        elif section == 'BLOCKS':
            if kind == 'BLOCK':
                name = val(tags, 2, '').casefold()
                if block is not None or not name or name in blocks:
                    raise ValueError('Неверная структура блока DXF.')
                block = (xy(tags), [], int(val(tags, 70, 0)))
                blocks[name] = block
            elif kind == 'ENDBLK' and block is not None:
                block = None
            elif block is not None and kind != 'ENDBLK':
                block[1].append((kind, tags))
            else:
                raise ValueError('Нарушена структура секции BLOCKS.')
    if not model or not eof:
        raise ValueError('Нет секции ENTITIES или признака конца EOF. Возможно, файл повреждён.')
    checkpoint(cancel)
    return Drawing(file, hashlib.sha256(data).hexdigest(), units, entities, blocks)


def xy(tags, x=10, y=20):
    return num(tags, x), num(tags, y)


def orientation(tags):
    vector = num(tags, 210), num(tags, 220), num(tags, 230, 1)
    if vector in ((0, 0, 1), (0, 0, -1)):
        return vector[2]
    raise Unsupported('наклонная плоскость')


def grouped_points(tags, code=10, extras=False):
    points = []
    for key, value in tags:
        if key == code:
            points.append([float(value), None, 0.])
        elif points and key in (code + 10, 42 if extras else code + 20):
            points[-1][1 if key == code + 10 else 2] = float(value)
    if any(p[1] is None for p in points):
        raise ValueError('У вершины DXF отсутствует Y.')
    return points


def entities_with_vertices(entities):
    it = iter(entities)
    for kind, tags in it:
        vertices = []
        if kind in ('POLYLINE', 'INSERT') and (kind == 'POLYLINE' or int(val(tags, 66, 0))):
            child = 'VERTEX' if kind == 'POLYLINE' else 'ATTRIB'
            for subkind, subtags in it:
                if subkind == 'SEQEND':
                    break
                if subkind != child:
                    raise ValueError(f'В {kind} отсутствует SEQEND.')
                vertices.append(subtags)
            else:
                raise ValueError(f'В {kind} отсутствует SEQEND.')
        yield kind, tags, vertices


@dataclass(frozen=True)
class Transform:
    a: float
    b: float
    c: float
    d: float
    x: float = 0.
    y: float = 0.

    def point(self, p):
        x, y = p
        return [self.a * x + self.b * y + self.x, self.c * x + self.d * y + self.y]

    def then(self, inner):
        return Transform(self.a * inner.a + self.b * inner.c, self.a * inner.b + self.b * inner.d,
                         self.c * inner.a + self.d * inner.c, self.c * inner.b + self.d * inner.d,
                         *self.point((inner.x, inner.y)))

    def similarity(self):
        u, v = math.hypot(self.a, self.c), math.hypot(self.b, self.d)
        return math.isclose(u, v, rel_tol=1e-13) and abs(self.a*self.b + self.c*self.d) <= 1e-13*u*v

    def bound(self):
        return math.hypot(self.a, self.b, self.c, self.d)


LINE = {'type': 'line'}


def edge(p, q, bulge, transform):
    """Return an endpoint and segment per piece, keeping circular arcs under similarities."""
    if not bulge:
        return [(transform.point(q), LINE)], False
    if transform.similarity() and abs(bulge) <= MAX_BULGE:
        sign = 1 if transform.a*transform.d - transform.b*transform.c > 0 else -1
        return [(transform.point(q), dict(type='arc', bulge=sign * bulge))], False
    _, radius, _, sweep = arc_geometry(p, q, bulge)
    # Sagitta <= radius * angle² / 8, scaled by a bound on the affine operator.
    count = max(2, math.ceil(abs(sweep) * math.sqrt(radius * transform.bound() / (8 * TOLERANCE))))
    if count >= MAX_SAMPLES:
        raise Unsupported('слишком много точек для допуска')
    return [(transform.point(arc_at(p, q, bulge, i/count) if i < count else q), LINE)
            for i in range(1, count + 1)], True


def make_polyline(vertices, closed, transform):
    cleaned = []
    for vertex in vertices:
        if cleaned and cleaned[-1][:2] == vertex[:2]:
            if cleaned[-1][2]:
                raise Unsupported('дуга с совпадающими концами')
            cleaned[-1] = vertex
        else:
            cleaned.append(vertex)
    vertices = cleaned
    if len(vertices) > 2 and closed and vertices[0][:2] == vertices[-1][:2]:
        vertices = vertices[:-1]
    if len(vertices) < 2:
        raise ValueError('В полилинии меньше двух вершин.')
    nodes = [transform.point(vertices[0][:2])]
    segments, approximated = [], False
    for i, p in enumerate(vertices if closed else vertices[:-1]):
        q = vertices[(i + 1) % len(vertices)]
        pieces, changed = edge(p[:2], q[:2], p[2], transform)
        approximated |= changed
        for endpoint, segment in pieces:
            nodes.append(endpoint)
            segments.append(segment)
            if len(nodes) > MAX_SAMPLES:
                raise Unsupported('слишком много точек для допуска')
    if closed:
        nodes.pop()
        if len(nodes) == 2:
            # The editor needs three distinct nodes even for two-segment loops.
            a, b = vertices[-1][:2], vertices[0][:2]
            bulge = vertices[-1][2]
            middle = arc_at(a, b, bulge, .5) if bulge else [(x+y)/2 for x,y in zip(a,b)]
            nodes.append(transform.point(middle))
            half = math.tan(math.atan(bulge) / 2)
            segments[-1:] = [dict(segments[-1], bulge=math.copysign(abs(half), segments[-1]['bulge']))] * 2 if bulge else [LINE, LINE]
    return dict(nodes=nodes, segments=segments, closed=closed, smooth=[]), approximated


def circular(kind, tags, transform):
    x, y = xy(tags)
    radius = num(tags, 40)
    if radius <= 0:
        raise ValueError('Радиус DXF должен быть положительным.')
    closed = kind == 'CIRCLE'
    begin = 0. if closed else num(tags, 50)
    sweep = 360. if closed else (num(tags, 51) - begin) % 360
    if not sweep:
        raise ValueError('У дуги нулевой угол.')
    count = 4 if closed else math.ceil(sweep / 90)
    bulge = math.tan(math.radians(sweep/count)/4)
    vertices = []
    for i in range(count if closed else count + 1):
        angle = math.radians(begin + sweep*i/count)
        vertices.append([x + radius*math.cos(angle), y + radius*math.sin(angle), bulge])
    return make_polyline(vertices, closed, transform)


def mix(a, b, t):
    return [(1-t)*x + t*y for x, y in zip(a, b)]


def bezier_span(control, knots, span, degree):
    """Blossom evaluation yields homogeneous Bézier controls on one knot span."""
    start, end = knots[span:span + 2]
    for i in range(degree + 1):
        work = control[span-degree:span+1]
        for r, value in enumerate([start]*(degree-i) + [end]*i, 1):
            for j in range(degree, r-1, -1):
                lo, hi = knots[span-degree+j], knots[span+1+j-r]
                work[j] = mix(work[j-1], work[j], (value-lo)/(hi-lo) if hi != lo else 0.)
        yield work[degree]


def point_segment_distance(p, a, b):
    dx, dy = b[0]-a[0], b[1]-a[1]
    denom = dx*dx + dy*dy
    t = max(0., min(1., ((p[0]-a[0])*dx + (p[1]-a[1])*dy)/denom)) if denom else 0.
    return math.dist(p, (a[0]+t*dx, a[1]+t*dy))


def flatten_rational(control, depth=0):
    points = [[x/w, y/w] for x,y,w in control]
    if max(point_segment_distance(p, points[0], points[-1]) for p in points) <= TOLERANCE:
        yield points[-1]
        return
    if depth == 30:
        raise Unsupported('сплайн слишком сложен для допуска')
    left, right = [control[0]], [control[-1]]
    while len(control) > 1:
        control = [mix(a,b,.5) for a,b in zip(control,control[1:])]
        left.append(control[0])
        right.append(control[-1])
    yield from flatten_rational(left, depth+1)
    yield from flatten_rational(right[::-1], depth+1)


def spline(tags, transform):
    points = grouped_points(tags)
    knots = [float(v) for k,v in tags if k == 40]
    weights = [float(v) for k,v in tags if k == 41] or [1.] * len(points)
    degree = int(val(tags, 71, 0))
    if not points:
        raise Unsupported('сплайн только с точками подгонки')
    if not 1 <= degree <= 20:
        raise Unsupported('степень сплайна вне диапазона 1–20')
    if (len(points) <= degree or len(knots) != len(points)+degree+1 or len(weights) != len(points)
            or any(a > b for a,b in zip(knots,knots[1:]))
            or any(not math.isfinite(w) or w <= 0 for w in weights)):
        raise ValueError('Неверные узлы или веса сплайна.')
    if max(p[2] for p in points) - min(p[2] for p in points) > EPS:
        raise Unsupported('сплайн вне плоскости XY')
    control = [(x*w,y*w,w) for p,w in zip(points,weights) for x,y in [transform.point(p[:2])]]
    nodes, segments = [], []
    approximate = degree > 3 or len(set(weights)) != 1
    for span in range(degree, len(points)):
        if knots[span] == knots[span+1]:
            continue
        piece = list(bezier_span(control,knots,span,degree))
        a = [coord/piece[0][2] for coord in piece[0][:2]]
        if nodes and math.dist(nodes[-1],a) > EPS:
            raise Unsupported('разрыв сплайна')
        if not nodes:
            nodes.append(a)
        if approximate:
            for p in flatten_rational(piece):
                if math.dist(nodes[-1],p) >= EPS:
                    nodes.append(p)
                    segments.append(LINE)
                if len(nodes) > MAX_SAMPLES:
                    raise Unsupported('слишком много точек для допуска')
        else:
            p = [[x/w,y/w] for x,y,w in piece]
            if degree == 1:
                segments.append(LINE)
            else:
                c1,c2 = (p[1],p[2]) if degree == 3 else (mix(p[0],p[1],2/3),mix(p[2],p[1],2/3))
                segments.append(dict(type='cubic',c1=c1,c2=c2))
            nodes.append(p[-1])
    if len(nodes) < 2:
        raise ValueError('Сплайн вырожден.')
    closed = math.dist(nodes[0],nodes[-1]) < EPS
    if int(val(tags,70,0)) & 1 and not closed:
        raise Unsupported('концы замкнутого сплайна расходятся')
    if closed:
        nodes.pop()
        if len(nodes) < 3 and not approximate and degree in (2,3):
            nodes, effective = [], nodes
            originals = segments
            segments = []
            for i, segment in enumerate(originals):
                a,b = effective[i],effective[(i+1)%len(effective)]
                for first,c1,c2,_ in split_cubic((a,segment['c1'],segment['c2'],b),.5):
                    nodes.append(list(first))
                    segments.append(dict(type='cubic',c1=list(c1),c2=list(c2)))
            if len(nodes) == 2:
                a,b = nodes
                segment = segments.pop()
                for i,(first,c1,c2,_) in enumerate(split_cubic((b,segment['c1'],segment['c2'],a),.5)):
                    if i:
                        nodes.append(list(first))
                    segments.append(dict(type='cubic',c1=list(c1),c2=list(c2)))
    return dict(nodes=nodes, segments=segments, closed=closed, smooth=[]), approximate


def convert(kind, tags, vertices, transform):
    if any(not math.isfinite(float(value)) for code,value in tags if 10 <= code <= 59):
        raise ValueError('В DXF есть неконечное число.')
    if kind == 'LINE':
        if abs(num(tags,30) - num(tags,31)) > EPS:
            raise Unsupported('линия вне плоскости XY')
        return make_polyline([(*xy(tags),0),(*xy(tags,11,21),0)],False,transform)
    if kind == 'SPLINE':
        return spline(tags, transform)
    transform = transform.then(Transform(orientation(tags),0,0,1))
    flags = int(val(tags, 70, 0))
    if kind == 'LWPOLYLINE':
        points = grouped_points(tags, extras=True)
        if len(points) != int(val(tags,90,len(points))):
            raise ValueError('Число вершин LWPOLYLINE не совпадает с DXF.')
    elif kind == 'POLYLINE':
        if flags & (2 | 4 | 8 | 16 | 32 | 64) or any(int(val(v,70,0)) & (1|8|16|32|64|128) for v in vertices):
            raise Unsupported('нет плоской полилинии с явными сегментами')
        points = [(*xy(v), num(v,42)) for v in vertices]
    else:
        return circular(kind,tags,transform)
    closed = bool(flags & 1)
    return make_polyline(points,closed,transform)


def make_path(curve, layer, color):
    points = flatten(curve)
    path = dict(id=uuid4().hex,layer=layer,color=color,role='unassigned',points=points)
    try:
        checked_points(curve)
    except ValueError as exc:
        path['draft_issue'] = str(exc)
    if 'draft_issue' in path or any(s['type'] != 'line' for s in curve['segments']):
        path['curve'] = curve
    return path


def extrema(path):
    curve = path.get('curve')
    if curve is None:
        yield from path['points']
        return
    yield from curve['nodes']
    for i, segment in enumerate(curve['segments']):
        a,b = ends(curve,i)
        if segment['type'] == 'arc':
            bulge = segment['bulge']
            _,_,start,sweep = arc_geometry(a,b,bulge)
            for angle in (0,math.pi/2,math.pi,3*math.pi/2):
                t = ((angle-start)%math.tau if sweep > 0 else (start-angle)%math.tau)/abs(sweep)
                if 0 < t < 1:
                    yield arc_at(a,b,bulge,t)
        elif segment['type'] == 'cubic':
            points = (a,segment['c1'],segment['c2'],b)
            for p,q,r,s in zip(*points):
                d,e,f = q-p,r-q,s-r
                u,v = d-2*e+f, 2*(e-d)
                if u == 0:
                    roots = [-d/v] if v else []
                else:
                    delta = v*v-4*u*d
                    roots = [(-v+sign*math.sqrt(delta))/(2*u) for sign in (-1,1)] if delta >= 0 else []
                for t in roots:
                    if 0 < t < 1:
                        yield cubic_at(points,t)


def preview_drawing(drawing, units, cancel=None):
    if units not in UNITS:
        raise ValueError('Выберите единицы DXF.')
    scale = UNITS[units][1]
    paths = []
    imported, skipped, approximated = Counter(), Counter(), Counter()
    drafts = visited = 0

    def visit(entities, transform, ancestry=(), inherited_layer='0', inherited_color=256):
        nonlocal visited, drafts
        for kind, tags, vertices in entities_with_vertices(entities):
            checkpoint(cancel)
            visited += 1
            if visited > 100000:
                raise ValueError('В DXF больше 100 000 развёрнутых объектов.')
            if not ancestry and (int(val(tags,67,0)) == 1 or val(tags,410,'Model').casefold() != 'model'):
                skipped[f'{kind} (лист)'] += 1
                continue
            layer = val(tags,8,'0')
            layer = inherited_layer if layer == '0' else layer
            color = abs(int(val(tags,62,256)))
            if color == 0:
                color = inherited_color
            try:
                if kind == 'INSERT':
                    name = val(tags,2,'').casefold()
                    if name not in drawing.blocks or name in ancestry or len(ancestry) >= 32:
                        raise Unsupported('отсутствующий, циклический или слишком вложенный блок')
                    base, children, flags = drawing.blocks[name]
                    if flags & (4 | 8 | 16):
                        raise Unsupported('внешняя ссылка')
                    sign = orientation(tags)
                    angle = math.radians(num(tags,50))
                    c,s = math.cos(angle),math.sin(angle)
                    sx,sy = num(tags,41,1),num(tags,42,1)
                    if not sx or not sy:
                        raise ValueError('Нулевой масштаб INSERT.')
                    local = Transform(c*sx,-s*sy,s*sx,c*sy)
                    bx,by = local.point(base)
                    x,y = xy(tags)
                    cols,rows = int(val(tags,70,1)),int(val(tags,71,1))
                    if min(cols,rows) < 1 or cols*rows > 100000:
                        raise ValueError('Недопустимый массив INSERT.')
                    axes = transform.then(Transform(sign,0,0,1))
                    for row in range(rows):
                        for col in range(cols):
                            checkpoint(cancel)
                            dx,dy = col*num(tags,44),row*num(tags,45)
                            moved = Transform(local.a,local.b,local.c,local.d,
                                              x-bx+c*dx-s*dy,y-by+s*dx+c*dy)
                            visit(children,axes.then(moved),ancestry+(name,),layer,color)
                    if vertices:
                        skipped['ATTRIB'] += len(vertices)
                elif kind in SUPPORTED:
                    curve, changed = convert(kind,tags,vertices,transform)
                    try:
                        path = make_path(curve,layer,color)
                    except ValueError as exc:
                        raise Unsupported(str(exc)) from exc
                    paths.append(path)
                    drafts += 'draft_issue' in path
                    imported[kind] += 1
                    if changed:
                        approximated[kind] += 1
                else:
                    skipped[kind] += 1
            except Unsupported as exc:
                skipped[f'{kind} ({exc})'] += 1
            except (ValueError, OverflowError) as exc:
                skipped[f'{kind}, слой «{layer}» ({exc})'] += 1

    visit(drawing.entities,Transform(scale,0,0,scale))
    if not paths:
        return Preview(None,None,imported,skipped,approximated,drafts)
    name = drawing.file.stem
    part = dict(id=uuid4().hex,name=name,size='',material='',source=drawing.file.name,
                original=1,mirror=0,paths=paths,circles=[],outline=None,explicit_roles=True)
    doc = dict(format='KnifePattern',version=8,name=name,
               source=dict(file=drawing.file.name,sha256=drawing.digest,scale=scale,kind='standard-dxf'),
               parts=[part],original=[deepcopy(part)])
    bounds = [math.inf,math.inf,-math.inf,-math.inf]
    for path in paths:
        for x,y in extrema(path):
            bounds = [min(bounds[0],x),min(bounds[1],y),max(bounds[2],x),max(bounds[3],y)]
    checkpoint(cancel)
    return Preview(doc,tuple(bounds),imported,skipped,approximated,drafts)

