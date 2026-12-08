# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""JSON path model shared by the editor and the KnifePart reader."""
import copy
from itertools import islice
import math

from curve_geometry import (arc_at, arc_cubic_count, cubic_at, cubic_loop, lerp, nearest_arc, nearest_cubic,
                            projection, sample_arc, sample_cubic, split_bulge, split_cubic, subtract)

TOLERANCE = .1
CHECK_TOLERANCE = .001
EPS = 1e-7
MAX_BULGE = 1000.
MAX_SAMPLES = 250000


def check_cancel(cancel):
    if cancel is not None and cancel():
        raise ValueError('Операция отменена.')


def coordinate(q):
    return isinstance(q, (list, tuple)) and len(q) == 2 and all(
        type(v) in (int, float) and -1e9 <= v <= 1e9 for v in q)


def ends(curve, i):
    pts = curve['nodes']
    return pts[i], pts[(i+1) % len(pts)]


def sample_segment(curve, i, tolerance=TOLERANCE):
    a,b = ends(curve, i)
    s = curve['segments'][i]
    if s['type'] == 'arc' and s['bulge']:
        samples = list(sample_arc(a,b,s['bulge'],tolerance))
        if len(samples) == 1:
            samples.insert(0, (.5, arc_at(a,b,s['bulge'],.5)))
    elif s['type'] == 'cubic':
        samples = list(islice(sample_cubic((a,s['c1'],s['c2'],b),tolerance),MAX_SAMPLES))
        if len(samples) == MAX_SAMPLES:
            raise ValueError('Кривая слишком велика для аппроксимации с заданной точностью.')
    else:
        samples = [(1., b)]
    return [(0., a)] + samples


def flatten(curve, tolerance=TOLERANCE, *, cancel=None):
    if not isinstance(curve, dict) or type(curve.get('closed')) is not bool:
        raise ValueError('Неверная запись контура с кривыми.')
    pts, segments, smooth = (curve.get(k) for k in ('nodes', 'segments', 'smooth'))
    if (not isinstance(pts,list) or len(pts) < (3 if curve['closed'] else 2)
        or not all(coordinate(p) for p in pts)
        or not isinstance(segments,list) or len(segments) != len(pts)-(not curve['closed'])
        or not isinstance(smooth,list) or any(type(i) is not int or not 0 <= i < len(pts) for i in smooth)
        or len(set(smooth)) != len(smooth)):
        raise ValueError('Неверные узлы, участки или признаки плавности.')
    result = [list(pts[0])]
    for i, segment in enumerate(segments):
        if cancel is not None and i % 128 == 0:
            check_cancel(cancel)
        a,b = ends(curve,i)
        if math.dist(a,b) < EPS or not isinstance(segment,dict):
            raise ValueError('Нулевой участок или неверный сегмент.')
        kind = segment.get('type')
        if kind == 'arc':
            bulge = segment.get('bulge')
            if type(bulge) not in (int,float) or not -MAX_BULGE <= bulge <= MAX_BULGE:
                raise ValueError('Недопустимый изгиб дуги.')
        elif kind == 'cubic':
            if not all(coordinate(segment.get(k)) for k in ('c1','c2')):
                raise ValueError('Неверные управляющие точки Безье.')
        elif kind != 'line':
            raise ValueError('Неизвестный тип участка.')
        for _, q in sample_segment(curve,i,tolerance)[1:]:
            if not coordinate(q) or len(result) >= MAX_SAMPLES:
                raise ValueError('Кривая слишком велика для аппроксимации с заданной точностью.')
            if math.dist(result[-1],q) > 1e-10:
                result.append(list(q))
    for i in smooth:
        pair = adjacent_handles(curve, i)
        if len(pair) != 2:
            raise ValueError('Плавный узел требует двух соседних Безье.')
        u,v = (subtract(segments[j][key],pts[i]) for j,key in pair)
        scale = math.hypot(*u)*math.hypot(*v)
        if scale and (abs(u[0]*v[1]-u[1]*v[0]) > 1e-8*scale or u[0]*v[0]+u[1]*v[1] > 0):
            raise ValueError('Ручки плавного узла должны быть сонаправлены по касательной.')
    if 'seam' in curve and (curve['seam'] is not True or curve['closed'] or list(pts[0])!=list(pts[-1])):
        raise ValueError('Неверные концы рассечённого контура.')
    if not curve['closed'] and not curve.get('seam') and math.dist(result[0],result[-1]) < EPS:
        raise ValueError('Открытая линия не может замыкаться.')
    return result


def checked_points(curve, *, cancel=None):
    from shapely.geometry import LineString, Polygon
    coarse = flatten(curve, cancel=cancel)
    for i, segment in enumerate(curve['segments']):
        if cancel is not None and i % 128 == 0:
            check_cancel(cancel)
        if segment['type']=='cubic':
            a,b = ends(curve,i)
            if cubic_loop((a,segment['c1'],segment['c2'],b)):
                raise ValueError('На участке Безье обнаружено самопересечение.')
    for points in (coarse, flatten(curve,CHECK_TOLERANCE,cancel=cancel)):
        check_cancel(cancel)
        geometry = Polygon(points) if curve['closed'] else LineString(points)
        if not geometry.is_valid or (geometry.area < 1e-6 if curve['closed'] else not geometry.is_simple):
            raise ValueError('Кривая создаёт самопересечение или вырожденный контур.')
    return coarse


def adjacent_handles(curve, i):
    segments = curve['segments']
    result = []
    if (i or curve['closed']) and segments[(i-1) % len(segments)]['type']=='cubic':
        result.append(((i-1) % len(segments), 'c2'))
    if i < len(segments) and segments[i]['type']=='cubic':
        result.append((i, 'c1'))
    return result


def from_polyline(path):
    pts = path['points']
    closed = len(pts)>2 and math.dist(pts[0],pts[-1])<EPS
    if closed and list(pts[0]) != list(pts[-1]):
        raise ValueError('Концы замкнутой линии должны точно совпадать перед преобразованием в кривую.')
    return dict(closed=closed, nodes=[list(q) for q in (pts[:-1] if closed else pts)],
                segments=[{'type':'line'} for _ in range(len(pts)-1)], smooth=[])


def bend(curve, i, position):
    a,b = ends(curve, i)
    dx,dy = subtract(b,a)
    d2 = dx*dx+dy*dy
    if d2 < EPS*EPS:
        raise ValueError('Концы дуги совпадают.')
    x,y = subtract(position,lerp(a,b,.5))
    return -2*(dx*y-dy*x)/d2


def nearest(curve, i, q):
    a,b = ends(curve,i)
    s = curve['segments'][i]
    if s['type']=='arc':
        return nearest_arc(a,b,s['bulge'],q)
    if s['type']=='cubic':
        return nearest_cubic((a,s['c1'],s['c2'],b),q)
    return projection(q,a,b)


def at(curve, i, t):
    a,b = ends(curve,i)
    s = curve['segments'][i]
    if s['type']=='arc':
        return arc_at(a,b,s['bulge'],t)
    if s['type']=='cubic':
        return cubic_at((a,s['c1'],s['c2'],b),t)
    return lerp(a,b,t)


def move_handle(curve, i, key, point):
    n = i if key=='c1' else (i+1) % len(curve['nodes'])
    anchor = curve['nodes'][n]
    curve['segments'][i][key] = list(point)
    if n in curve['smooth']:
        vector = subtract(point,anchor)
        length = math.hypot(*vector)
        if length:
            for j, other in adjacent_handles(curve,n):
                if (i,key) != (j,other):
                    segment = curve['segments'][j]
                    ratio = math.dist(anchor,segment[other])/length
                    segment[other] = [a-v*ratio for a,v in zip(anchor,vector)]


def make_segment(a,b,old,kind,value):
    if kind=='arc':
        return dict(type='arc',bulge=value)
    if kind=='line':
        return dict(type='line')
    if old['type']=='cubic':
        return old
    bulge = old.get('bulge',0.)
    if bulge:
        # One tangent-matched cubic per arc. Retain both original endpoints.
        angle = 2*math.atan(bulge)
        dx,dy = subtract(b,a)
        scale = (1+bulge*bulge)/3
        x,y = math.cos(angle)*scale,math.sin(angle)*scale
        c1 = [a[0]+dx*x+dy*y,a[1]+dy*x-dx*y]
        c2 = [b[0]-dx*x+dy*y,b[1]-dy*x-dx*y]
    else:
        c1,c2 = list(lerp(a,b,1/3)),list(lerp(a,b,2/3))
    return dict(type='cubic',c1=c1,c2=c2)


def split_arc_for_cubic(curve,i):
    a,b = ends(curve,i)
    bulge = curve['segments'][i]['bulge']
    count = arc_cubic_count(math.dist(a,b),bulge)
    if count == 1:
        return
    nodes = [list(arc_at(a,b,bulge,j/count)) for j in range(1,count)]
    small = math.tan(math.atan(bulge)/count)
    curve['nodes'][i+1:i+1] = nodes
    curve['segments'][i:i+1] = [dict(type='arc',bulge=small) for _ in range(count)]
    curve['smooth'] = [n+(count-1 if n>i else 0) for n in curve['smooth']]


def edit_curve(curve, *, moves=None, remove=(), insert=None, midpoint=False,
               convert=None, conversions=(), handle=None, smooth=None):
    out = copy.deepcopy(curve)
    pts, segs = out['nodes'], out['segments']
    for i,q in (moves or {}).items():
        if not coordinate(q) or max(map(abs,q)) >= 100000:
            raise ValueError('Координаты точки должны быть конечными и меньше 100 000 мм по модулю.')
        delta = subtract(q,pts[i])
        for j,key in adjacent_handles(out,i):
            segs[j][key] = [v+d for v,d in zip(segs[j][key],delta)]
        pts[i] = list(q)
    if out.get('seam') and pts[0]!=pts[-1]:
        out.pop('seam')
    if remove:
        if any(s['type'] != 'line' and (i in remove or (i+1)%len(pts) in remove) for i,s in enumerate(segs)):
            raise ValueError('Преобразуйте примыкающие кривые в линии перед удалением узла.')
        kept = [i for i in range(len(pts)) if i not in remove]
        ends_at = kept[1:]+(kept[:1] if out['closed'] else [])
        out['segments'] = [segs[i] if (i+1)%len(pts)==j else {'type':'line'} for i,j in zip(kept,ends_at)]
        out['nodes'] = [pts[i] for i in kept]
        out['smooth'] = [n for n,i in enumerate(kept) if i in out['smooth']]
    if insert is not None:
        i, q = insert
        t = .5 if midpoint else nearest(out,i,q)
        new = at(out,i,t)
        if t <= 1e-9 or t >= 1-1e-9 or any(math.dist(new,p)<EPS for p in pts):
            raise ValueError('На этом месте уже есть точка.')
        a,b = ends(out,i)
        s = segs[i]
        other = dict(s)
        out['smooth'] = [n+(n>i) for n in out['smooth']]
        if s['type']=='cubic':
            left,right = split_cubic((a,s['c1'],s['c2'],b),t)
            s.update(c1=list(left[1]),c2=list(left[2]))
            other.update(c1=list(right[1]),c2=list(right[2]))
            if min(math.dist(new,left[2]),math.dist(new,right[1]))>EPS:
                out['smooth'].append(i+1)
        elif s['type']=='arc':
            s['bulge'],other['bulge'] = split_bulge(s['bulge'],t)
        pts.insert(i+1,list(new))
        segs.insert(i+1,other)
    for i, kind, value in sorted(([convert] if convert is not None else conversions),reverse=True):
        if convert is None and segs[i]['type']==kind:
            continue
        before = len(segs)
        if kind=='cubic' and segs[i]['type']=='arc':
            split_arc_for_cubic(out,i)
        count = len(segs)-before+1
        for j in range(i,i+count):
            a,b = ends(out,j)
            segs[j] = make_segment(a,b,segs[j],kind,value)
        if count>1:
            out['smooth'].extend(range(i+1,i+count))
    if convert is not None or conversions:
        out['smooth'] = [n for n in out['smooth'] if len(adjacent_handles(out,n))==2]
    if handle is not None:
        move_handle(out,*handle)
    if smooth is not None:
        i, enabled = smooth
        if not enabled:
            out['smooth'] = [n for n in out['smooth'] if n != i]
        elif i not in out['smooth']:
            pair = adjacent_handles(out,i)
            if len(pair)!=2:
                raise ValueError('Плавный узел требует двух соседних Безье.')
            out['smooth'].append(i)
            j,key = max(pair, key=lambda entry: math.dist(pts[i],segs[entry[0]][entry[1]]))
            move_handle(out,j,key,segs[j][key])
    return out


def reverse_curve(curve):
    out = copy.deepcopy(curve)
    out['nodes'].reverse()
    out['segments'].reverse()
    if out['closed']:
        out['segments'].append(out['segments'].pop(0))
    for segment in out['segments']:
        if segment['type']=='arc':
            segment['bulge'] *= -1
        elif segment['type']=='cubic':
            segment['c1'],segment['c2'] = segment['c2'],segment['c1']
    out['smooth'] = sorted(len(out['nodes'])-1-n for n in out['smooth'])
    return out


def close_curve(curve):
    out = copy.deepcopy(curve)
    if out['closed']:
        raise ValueError('Контур уже замкнут.')
    if out.get('seam'):
        out['nodes'].pop()
        out.pop('seam')
    else:
        out['segments'].append({'type':'line'})
    out['closed'] = True
    checked_points(out)
    return out


def cut_curve(curve,index,point=None, *, allow_seam=False):
    out = edit_curve(curve,insert=(index,point)) if point is not None else copy.deepcopy(curve)
    i = index+1 if point is not None else index
    nodes,segs,smooth = out['nodes'],out['segments'],out['smooth']
    if out['closed']:
        new_nodes = nodes[i:]+nodes[:i+1]
        return [dict(closed=False,seam=True,nodes=new_nodes,segments=segs[i:]+segs[:i],
                     smooth=sorted((n-i)%len(nodes) for n in smooth if n!=i))]
    if not 0<i<len(nodes)-1:
        raise ValueError('Выберите внутреннюю точку открытой линии.')
    if out.get('seam') and not allow_seam:
        raise ValueError('Сначала разнесите совпадающие концы рассечённого контура.')
    return [dict(closed=False,nodes=nodes[:i+1],segments=segs[:i],smooth=[n for n in smooth if n<i]),
            dict(closed=False,nodes=nodes[i:],segments=segs[i:],smooth=[n-i for n in smooth if n>i])]


def empty_curve():
    return dict(closed=False,nodes=[],segments=[],smooth=[])


def append_section(curve,point,segment=None,*,pencil=False,join_smooth=False,check=True):
    """Append one confirmed point; the pencil may update the previous handle."""
    out = copy.deepcopy(curve)
    nodes,segs = out['nodes'],out['segments']
    if not coordinate(point):
        raise ValueError('Неверные координаты точки.')
    if not nodes:
        nodes.append(list(point))
        return out
    a,b = nodes[-1],list(point)
    length = math.dist(a,b)
    if length < .001:
        raise ValueError('Новые точки должны отстоять друг от друга хотя бы на 0,001 мм.')
    if pencil:
        segment = make_segment(a,b,{'type':'line'},'cubic',None)
        if join_smooth:
            v,w = subtract(a,nodes[-2]),subtract(b,a)
            previous = math.hypot(*v)
            direction = [x/previous+y/length for x,y in zip(v,w)]
            norm = math.hypot(*direction)
            if norm < .05:
                raise ValueError('Почти полный разворот. Выберите угловую точку или измените направление.')
            arm = min(previous,length)/3
            offset = [arm*d/norm for d in direction]
            segs[-1]['c2'] = [q-d for q,d in zip(a,offset)]
            segment['c1'] = [q+d for q,d in zip(a,offset)]
            out['smooth'].append(len(nodes)-1)
    nodes.append(b)
    segs.append(copy.deepcopy(segment) if segment else {'type':'line'})
    if check:
        checked_points(out)
    return out
