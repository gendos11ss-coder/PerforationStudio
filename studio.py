# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Project data and geometry operations. Coordinates are millimetres, Y up."""
from collections import Counter
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import re
import tempfile

import numpy as np
import shapely
from shapely.affinity import affine_transform
from shapely.geometry import Polygon, Point, mapping, shape
from shapely.validation import explain_validity

import curve_path as curves
import standard_dxf
import scan_background
import workflow_geometry as workflow
from punch_program import checkpoint, dst_data, nearest_points
from punch_optimize import score

LIMIT = 10000
LIMIT_ERROR = 'В проекте допустимо не более 10 000 центров.'
IDENTITY = [1, 0, 0, 1, 0, 0]


def fresh():
    return dict(format='PerforationStudio', version=2, units='mm', paths=[],
                imports=[], offset=None, centers=[], diameter=2, fill=None,
                verified=False, route=None, origin=[0, 0], search=[12, 5], contour_groups=[])


def total_centers(project):
    return (len(project['centers']) + sum(len(group['centers']) for group in project.get('contour_groups', []))
            + sum(len(item['punch']['centers']) for _, item in workflow.paths(project))
            + sum(len(group['centers']) for group in project.get('fill_groups', [])))


def validate_centers(project):
    if total_centers(project) > LIMIT:
        raise ValueError(LIMIT_ERROR)
    if not curves.coordinate(project['origin']) or not all(curves.coordinate(p) for p in project['centers']):
        raise ValueError('Неверные координаты проекта.')
    for index, group in enumerate(project.get('fill_groups', [])):
        if (not isinstance(group['name'], str) or not 0 < group['diameter'] <= 100
                or not all(curves.coordinate(q) for q in group['centers'])):
            raise ValueError('Неверные данные группы заполнения.')
        if group.get('route') is not None:
            current_route(project, fill_group=index)
    for group in project.get('contour_groups', []):
        if (group['route'] != 'contour' or group['mode'] not in ('uniform', 'exact') or
                type(group['reverse']) is not bool or type(group['start_node']) is not int or
                group['start_node'] < 0 or not group['centers'] or
                not all(curves.coordinate(p) for p in group['centers']) or
                not all(type(group[k]) in (int,float) and math.isfinite(group[k]) and group[k] > 0
                        for k in ('requested_step','actual_step','closure'))):
            raise ValueError('Неверные данные группы проколов по контуру.')


def atomic(path, data):
    path = Path(path)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.perforation-')
    try:
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def save(path, project):
    validate_centers(project)
    advanced = workflow.paths(project) or any(k in project for k in ('scan', 'draft', 'manual_paths'))
    version = (4 if 'fill_groups' in project or project['version'] == 4 else
               3 if advanced or project['version'] == 3 else 2)
    atomic(path, json.dumps(dict(project,version=version), ensure_ascii=False, allow_nan=False).encode('utf-8'))


def load(path):
    result = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if (result.get('format') != 'PerforationStudio' or result.get('version') not in (1, 2, 3, 4)
            or result.get('units') != 'mm'):
        raise ValueError('Неизвестный формат проекта или версия.')
    result.setdefault('contour_groups', [])
    validate_centers(result)
    result['version'] = max(2, result['version'])
    if 'manual_paths' in result and type(result['manual_paths']) is not bool:
        raise ValueError('Неверный режим порядка путей.')
    if scan := result.get('scan'):
        if (not scan_background.valid_dpi(scan['dpi']) or not curves.coordinate(scan['anchor'])
                or type(scan['visible']) is not bool or not 0 <= scan['opacity'] <= 1):
            raise ValueError('Неверные настройки подложки.')
        scan_background.decode(scan)
    identities = set()
    for _, item in workflow.paths(result):
        options = item['punch']
        if (item['role'] != 'unassigned' or not isinstance(options['id'], str)
                or options['id'] in identities):
            raise ValueError('Неверный идентификатор или назначение пути проколов.')
        identities.add(options['id'])
        if workflow.sample(item['curve'], options, LIMIT) != options['centers']:
            raise ValueError('Центры пути не соответствуют его форме и шагу.')
    objects = result['paths']
    if result.get('draft', {}).get('nodes'):
        objects = [*objects, {'curve': result['draft']}]
    for obj in objects:
        c = obj['curve']
        if len(c['segments']) != len(c['nodes']) - int(not c['closed']):
            raise ValueError('Неверная структура кривой.')
        if (not all(curves.coordinate(p) for p in c['nodes'])
                or any(s['type'] not in ('line','arc','cubic') for s in c['segments'])
                or any(not curves.coordinate(s[k]) for s in c['segments'] if s['type'] == 'cubic' for k in ('c1','c2'))
                or any(not math.isfinite(s['bulge']) or abs(s['bulge']) > curves.MAX_BULGE
                       for s in c['segments'] if s['type'] == 'arc')):
            raise ValueError('Неверные координаты или параметры кривой.')
    if result['route']:
        current_route(result)
    return result


def obj(curve, layer='0', color=256):
    return dict(curve=curve, role='unassigned', layer=layer, color=color)


def polyline(points, closed=False):
    nodes = [list(p) for p in points]
    return dict(nodes=nodes, closed=closed, smooth=[],
                segments=[dict(type='line') for _ in range(len(nodes) - int(not closed))])


def hpgl(path, factor, cancel=None):
    if not math.isfinite(factor) or not 0 < factor <= 1000:
        raise ValueError('Введите положительный масштаб в мм на единицу.')
    commands, skipped = Counter(), Counter()
    objects, stroke = [], []
    pos, down, absolute, pen = (0., 0.), False, True, 0
    text = Path(path).read_text(encoding='ascii')
    token = re.compile(r'([A-Za-z]{2})([^A-Za-z;]*)')
    if re.search(r'\b(?:LB|DT)', text, re.I):
        raise ValueError('HPGL содержит текст LB/DT с особым терминатором. Импорт остановлен.')

    drew = False

    def finish():
        nonlocal drew
        if len(stroke) > 1:
            closed = len(stroke) >= 4 and stroke[0] == stroke[-1]
            objects.append(obj(polyline(stroke[:-1] if closed else stroke, closed), f'SP{pen}', pen))
        elif drew:
            skipped['PD (без отрезка)'] += 1
        stroke.clear()
        drew = False

    cursor = 0
    for match in token.finditer(text):
        checkpoint(cancel)
        if text[cursor:match.start()].strip(' \t\r\n;'):
            raise ValueError('HPGL содержит нераспознанные данные между командами.')
        cursor = match.end()
        cmd, data = match[1].upper(), match[2].strip()
        commands[cmd] += 1
        if cmd in ('IN', 'DF'):
            finish()
            pos, down, absolute, pen = (0., 0.), False, True, 0
        elif cmd == 'SP':
            finish()
            pen = int(data or '0')
        elif cmd in ('PA', 'PR', 'PU', 'PD'):
            if cmd in ('PA', 'PR'):
                absolute = cmd == 'PA'
            if cmd == 'PU':
                finish()
                down = False
            elif cmd == 'PD':
                down = True
                drew = True
            values = [float(v) for v in re.split(r'[,\s]+', data)] if data else []
            if len(values) % 2 or any(not math.isfinite(v) for v in values):
                raise ValueError(f'Неверная пара координат {cmd}.')
            for x, y in zip(values[::2], values[1::2]):
                target = (x, y) if absolute else (pos[0]+x, pos[1]+y)
                if down and target != pos:
                    drew = True
                    if not stroke:
                        stroke.append(tuple(v*factor for v in pos))
                    stroke.append(tuple(v*factor for v in target))
                pos = target
        elif cmd in ('VS', 'FS', 'PW', 'LT', 'WU', 'PT'):
            skipped[cmd + ' (настройка пера)'] += 1
        else:
            raise ValueError(f'HPGL: команда {cmd} не поддерживается. Она может менять координаты или геометрию.')
    if text[cursor:].strip(' \t\r\n;') or not commands:
        raise ValueError('Файл не содержит читаемых команд HPGL.')
    finish()
    return objects, commands, skipped


def imported(path, units, cancel=None):
    if Path(path).suffix.lower() == '.dxf':
        drawing = standard_dxf.read_drawing(path, cancel)
        preview = standard_dxf.preview_drawing(drawing, units, cancel)
        paths = preview.document['parts'][0]['paths'] if preview.document else []
        objects = [dict(obj(p.get('curve') or curves.from_polyline(p), p['layer'], p['color']),
                        issue=p.get('draft_issue')) for p in paths]
        return objects, dict(scale=standard_dxf.UNITS[units][1], bounds=preview.bounds,
                             imported=preview.imported, skipped=preview.skipped,
                             approximated=preview.approximated, drafts=preview.drafts)
    objects, commands, skipped = hpgl(path, units, cancel)
    points = [p for o in objects for p in o['curve']['nodes']]
    x, y = zip(*points) if points else ([], [])
    return objects, dict(scale=units, bounds=[min(x), min(y), max(x), max(y)] if points else None,
                         commands=commands, skipped=skipped)


def outline(project):
    outer, holes = [], []
    for index, item in enumerate(project['paths']):
        role = item['role']
        if role not in ('outer', 'hole'):
            continue
        c = item['curve']
        if not c['closed']:
            raise ValueError(f'Объект {index+1}: контур открыт.')
        points = curves.flatten(c, curves.CHECK_TOLERANCE)
        ring = Polygon(points)
        if not ring.is_valid or ring.area <= 0:
            raise ValueError(f'Объект {index+1}: {explain_validity(ring)}')
        (outer if role == 'outer' else holes).append(points)
    if len(outer) != 1:
        raise ValueError('Назначьте один внешний контур.')
    polygon = Polygon(outer[0], holes)
    if not polygon.is_valid or polygon.area <= 0:
        raise ValueError(f'Проверьте контуры и вырезы: {explain_validity(polygon)}')
    return polygon


def area(project):
    return shape(project['offset']['area']) if project['offset'] else outline(project)


def invalidate(project, *, geometry=False):
    project['route'] = None
    if geometry:
        project['verified'] = False


def side_offset(polygon, distances):
    # Intersections of adjacent offset support lines for a straight shell.
    points = np.asarray(polygon.exterior.coords[:-1])
    vectors = np.roll(points, -1, axis=0) - points
    normal = vectors[:, [1, 0]] * [1, -1] * (1 if polygon.exterior.is_ccw else -1)
    normal /= np.linalg.norm(normal, axis=1)[:, None]
    levels = np.sum(normal*points, axis=1) + distances
    corners = []
    for i in range(len(points)):
        matrix = normal[[i-1, i]]
        if abs(np.linalg.det(matrix)) < 1e-8:
            if math.isclose(distances[i-1],distances[i],abs_tol=1e-8) and np.dot(*matrix) > 0:
                corners.append(points[i]+normal[i]*distances[i])
                continue
            raise ValueError('Для соседних коллинеарных сторон задайте один отступ или объедините стороны.')
        corner = np.linalg.solve(matrix, levels[[i-1, i]])
        if math.dist(corner,points[i]) > 20*max(abs(distances[i-1]),abs(distances[i]),1e-6):
            raise ValueError('Слишком острый угол для этих отступов.')
        corners.append(corner)
    edges = np.roll(corners,-1,axis=0)-corners
    if np.any(np.sum(edges*vectors,axis=1) <= 1e-8):
        raise ValueError('Отступ уничтожает одну из сторон. Уменьшите расстояние.')
    return Polygon(corners, polygon.interiors)


def offset_hole_rings(source, current, independent):
    rings = list(current.interiors)
    if independent or not rings:
        return rings
    # Older GEOS buffers could reorder holes when rebuilding the complete polygon.
    shapes = [Polygon(ring) for ring in rings]
    tree = shapely.STRtree(shapes)
    order = []
    matched = set()
    for ring in source.interiors:
        hole = Polygon(ring)
        matches = [int(i) for i in tree.query(hole, predicate='intersects')
                   if hole.intersection(shapes[i]).area > 0]
        if len(matches) != 1 or matches[0] in matched:
            raise ValueError('Не удалось сопоставить вырезы старого отступа. Уберите отступ и постройте его заново.')
        order.append(matches[0])
        matched.add(matches[0])
    return [rings[i] for i in order]


def offset_ring(ring, distance, name):
    if distance == 0:
        return ring
    polygon = Polygon(ring).buffer(distance, join_style='mitre', mitre_limit=5)
    if polygon.geom_type != 'Polygon' or polygon.is_empty or not polygon.is_valid or polygon.interiors:
        raise ValueError(f'{name}: отступ убирает, разделяет или повреждает границу. Уменьшите величину.')
    return polygon.exterior


def offset(project, distance=0., sides=None, *, holes=None):
    """Rebuild selected rings from the source, preserving all other current rings."""
    old = project['offset']
    source = shape(old['source']) if old else outline(project)
    current = shape(old['area']) if old else source
    holes = holes or {}
    if distance is None and not holes:
        raise ValueError('Выберите контуры для отступа.')
    if ((distance is not None and not math.isfinite(distance))
            or any(not math.isfinite(v) for v in (sides or {}).values())
            or any(not math.isfinite(v) for v in holes.values())):
        raise ValueError('Расстояния должны быть конечными.')
    if any(type(i) is not int or not 0 <= i < len(source.interiors) for i in holes):
        raise ValueError('Выбранного выреза нет в исходной области.')
    rings = offset_hole_rings(source, current, not old or old.get('independent', False))
    for i, value in holes.items():
        rings[i] = offset_ring(source.interiors[i], value, f'Вырез № {i+1}')
    shell = current.exterior
    if distance is not None:
        if sides:
            curve = next(o['curve'] for o in project['paths'] if o['role'] == 'outer')
            if any(s['type'] != 'line' for s in curve['segments']):
                raise ValueError('Разные отступы доступны для прямых сторон.')
            shell = side_offset(Polygon(source.exterior),
                                [sides.get(i, distance) for i in range(len(curve['segments']))]).exterior
        else:
            shell = offset_ring(source.exterior, distance, 'Внешний контур')
    result = Polygon(shell, rings)
    if result.is_empty or not result.is_valid or result.area <= 0:
        raise ValueError(f'Отступ создаёт недопустимую область: {explain_validity(result)}. Уменьшите величину.')
    previous = old or {}
    distances = dict(previous.get('hole_distances', {}), **{str(k): v for k, v in holes.items()})
    project['offset'] = dict(source=mapping(source), area=mapping(result), independent=True,
                             distance=previous.get('distance', 0.) if distance is None else distance,
                             sides=previous.get('sides', {}) if distance is None else
                             {str(k): v for k, v in (sides or {}).items()}, hole_distances=distances)
    invalidate(project, geometry=True)


def transform(project, dx, dy, degrees=0, pivot=(0, 0), *, preview=False):
    if not all(math.isfinite(v) for v in (dx, dy, degrees, *pivot)):
        raise ValueError('Введите конечные координаты и угол.')
    if dx == dy == degrees % 360 == 0:
        return
    angle = math.radians(degrees)
    c, s = math.cos(angle), math.sin(angle)
    x, y = pivot
    tx, ty = x-c*x+s*y+dx, y-s*x-c*y+dy

    def moved(p):
        x, y = p
        return [c*x-s*y+tx, s*x+c*y+ty]

    for item in project['paths']:
        curve = item['curve']
        curve['nodes'] = [moved(p) for p in curve['nodes']]
        for segment in curve['segments']:
            for handle in ('c1', 'c2'):
                if handle in segment:
                    segment[handle] = moved(segment[handle])
        if 'punch' in item:
            item['punch']['centers'] = ([moved(q) for q in item['punch']['centers']] if preview else
                                        workflow.sample(curve, item['punch'], LIMIT))
    project['centers'] = [moved(p) for p in project['centers']]
    for group in project.get('contour_groups', []):
        group['centers'] = [moved(p) for p in group['centers']]
    for group in project.get('fill_groups', []):
        group['centers'] = [moved(p) for p in group['centers']]
        group.pop('route', None)
        a,b,d,e,u,v = group['config']['frame']
        group['config']['frame'] = [c*a-s*d, c*b-s*e, s*a+c*d, s*b+c*e, *moved((u,v))]
        group['config']['angle'] += degrees
    if project['offset']:
        for key in ('source', 'area'):
            project['offset'][key] = mapping(affine_transform(shape(project['offset'][key]), [c,-s,s,c,tx,ty]))
    if project['fill']:
        a,b,d,e,u,v = project['fill'].get('frame', IDENTITY)
        project['fill']['frame'] = [c*a-s*d, c*b-s*e, s*a+c*d, s*b+c*e, *moved((u,v))]
    invalidate(project)


def generate(region, config, cancel=None, progress=None, *, limit=LIMIT):
    px, py, sx, sy, clearance = (config[k] for k in ('px','py','sx','sy','clearance'))
    if not all(math.isfinite(v) for v in (px,py,sx,sy,clearance)) or min(px,py) <= 0 or clearance < 0:
        raise ValueError('Шаг должен быть больше нуля, отступ — от нуля. Допустимы конечные числа.')
    a,b,d,e,tx,ty = config.get('frame', IDENTITY)
    local = affine_transform(region, [a,d,b,e,-a*tx-d*ty,-b*tx-e*ty])
    x0,y0,x1,y1 = local.bounds
    # Preserve lattice phase for negative offsets and staggered rows.
    x0 += sx % px - px
    y0 += sy % (2*py if config['stagger'] else py) - (2*py if config['stagger'] else py)
    cols = math.floor((x1-x0)/px+1e-9)+1
    rows = math.floor((y1-y0)/py+1e-9)+1
    if cols*rows > 2_000_000:
        raise ValueError('Сетка слишком плотная для проверки. Увеличьте шаг.')
    boundary = local.boundary
    shapely.prepare(local)
    accepted = []
    for start in range(0, cols*rows, 1024):
        checkpoint(cancel)
        row, col = np.divmod(np.arange(start, min(cols*rows, start+1024)), cols)
        x = x0+col*px+(row % 2)*(px/2 if config['stagger'] else 0)
        y = y0+row*py
        points = shapely.points(x, y)
        good = shapely.contains(local, points)
        # The strict containment test already excludes boundary and exterior points.
        if good.all():
            good = shapely.distance(boundary, points) >= clearance-1e-8
        elif good.any():
            good[good] = shapely.distance(boundary, points[good]) >= clearance-1e-8
        accepted.extend(zip((a*x[good]+b*y[good]+tx).tolist(), (d*x[good]+e*y[good]+ty).tolist()))
        if len(accepted) > limit:
            raise ValueError(f'Заполнение превышает доступный остаток ({limit}). Лимит проекта — 10 000 центров.')
        if progress:
            progress(len(accepted))
    checkpoint(cancel)
    return [list(p) for p in accepted]


def check_centers(project, cancel=None, progress=None):
    points = project['centers']
    if len({tuple(p) for p in points}) != len(points):
        raise ValueError('Есть совпадающие центры. Исправьте их вручную.')
    region = area(project)
    boundary = region.boundary
    distance = (project['fill'] or {}).get('clearance', 0)
    for i, p in enumerate(points, 1):
        if i % 128 == 1:
            checkpoint(cancel)
            if progress:
                progress(i, len(points))
        pt = Point(p)
        if not region.contains(pt) or boundary.distance(pt) < distance-1e-8:
            raise ValueError(f'Центр {i} ({p[0]:.3f}, {p[1]:.3f}) вне области или нарушает отступ.')


def current_route(project, *, fill_group=None):
    source = project if fill_group is None else project['fill_groups'][fill_group]
    record = source.get('route')
    points = [tuple(p) for p in source['centers']]
    route = [tuple(p) for p in record['route']] if record else []
    if not 1 <= len(route) <= LIMIT or Counter(route) != Counter(points):
        raise ValueError('Рассчитайте маршрут для текущих центров.')
    return route


def simple_route(points, cancel=None, progress=None):
    if not 1 <= len(points) <= LIMIT or len(set(map(tuple, points))) != len(points):
        raise ValueError('Для простого маршрута нужно от 1 до 10 000 различных центров.')
    route = nearest_points(list(map(tuple, points)), cancel, progress)
    checkpoint(cancel)
    value = list(score(route))
    return dict(route=[list(p) for p in route], baseline=value, best=value[:],
                variants=0, seconds=0., stopped=False, cancelled=False, next_variant=0, method='simple')


def export_data(project, label, cancel=None, progress=None, *, group=None, manual=False, fill_group=None):
    if total_centers(project) > LIMIT:
        raise ValueError(LIMIT_ERROR)
    if fill_group is not None:
        points = project['fill_groups'][fill_group]['centers']
        if not points:
            raise ValueError('У выбранной группы нет проколов.')
        if project['fill_groups'][fill_group].get('route') is not None:
            route = current_route(project, fill_group=fill_group)
        else:
            route = nearest_points(list(map(tuple,points)),cancel,progress)
        return dst_data(route,project['origin'],label,cancel)
    if manual:
        if not project.get('manual_paths') or not workflow.paths(project):
            raise ValueError('Включите ручной порядок и добавьте пути проколов.')
        route, breaks = [], set()
        for _, item in workflow.paths(project):
            breaks.add(len(route))
            route.extend(item['punch']['centers'])
        return dst_data(route, project['origin'], label, cancel, breaks=breaks)
    if group is not None:
        return dst_data(project['contour_groups'][group]['centers'], project['origin'], label, cancel)
    route = current_route(project)
    if not project['verified']:
        raise ValueError('Проверьте центры для текущей области.')
    check_centers(project,cancel,progress)
    return dst_data(route, project['origin'], label, cancel)


def export(project, path):
    atomic(path, export_data(project, Path(path).stem))
