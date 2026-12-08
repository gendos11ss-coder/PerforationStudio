# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Editable perforation paths and independent offset geometry."""
from bisect import bisect_right
from copy import deepcopy
import math

import shapely
from shapely.geometry import LineString, Polygon
from shapely.validation import explain_validity

import contour_output
import curve_path as curves
from curve_geometry import arc_at, cubic_at, lerp


def parameters(step, mode='uniform', start=0, reverse=False, omit_end=False):
    return dict(step=step, mode=mode, start=start, reverse=reverse, omit_end=omit_end)


def sample(curve, options, available):
    step, mode, start, reverse = (options[k] for k in ('step', 'mode', 'start', 'reverse'))
    if (type(step) not in (int, float) or not math.isfinite(step) or step <= 0
            or mode not in ('uniform', 'exact') or type(start) is not int
            or not 0 <= start < len(curve['nodes']) or type(reverse) is not bool
            or type(options.get('omit_end', False)) is not bool):
        raise ValueError('Проверьте шаг, режим, начало и направление пути.')
    if curve['closed']:
        return contour_output.contour_group(curve, step, mode, start, reverse, available)['centers']
    if start != 0:
        raise ValueError('Открытый путь начинается с одного из концов. Используйте смену направления.')
    curves.flatten(curve)
    if reverse:
        curve = curves.reverse_curve(curve)
    cumulative, sections = [0.], []
    for length, _, _, evaluator in contour_output.pieces(curve, None):
        if length > curves.EPS:
            cumulative.append(cumulative[-1] + length)
            sections.append(evaluator)
    total = cumulative[-1]
    if not sections:
        raise ValueError('Для пути нужен участок ненулевой длины.')
    ratio = total / step
    if not math.isfinite(ratio) or ratio > available + 1:
        raise ValueError(f'На путь осталось {available} центров. Увеличьте шаг. Лимит проекта — 10 000.')
    if mode == 'uniform':
        intervals = min((max(1, math.floor(ratio)), max(1, math.ceil(ratio))),
                        key=lambda n: abs(total / n - step))
        pitch = total / intervals
    else:
        rounded = round(ratio)
        intervals = rounded if rounded and math.isclose(ratio, rounded, rel_tol=0, abs_tol=1e-10) else math.floor(ratio)
        pitch = step
    lands_on_end = math.isclose(intervals * pitch, total, rel_tol=0, abs_tol=1e-9)
    count = intervals + 1 - int(lands_on_end and options.get('omit_end', False))
    if not 1 <= count <= available:
        raise ValueError(f'Путь даёт {count} центров, доступно {available}. Лимит проекта — 10 000.')
    centers = [curve['nodes'][0][:]]
    for i in range(1, count):
        position = min(total, i * pitch)
        j = min(len(sections) - 1, bisect_right(cumulative, position) - 1)
        t = (position - cumulative[j]) / (cumulative[j+1] - cumulative[j])
        kind, a, b, c = sections[j]
        point = cubic_at(a, b + (c-b)*t) if kind == 'cubic' else arc_at(a,b,c,t) if c else lerp(a,b,t)
        centers.append(list(point))
    return centers


def paths(project):
    return [(i, item) for i, item in enumerate(project['paths']) if 'punch' in item]


def update(project, previous, limit):
    def signature(item):
        return item['curve'], {k: v for k, v in item['punch'].items() if k != 'centers'}

    unchanged = {}
    for _, item in paths(previous):
        unchanged.setdefault(item['punch']['id'], item)
    pending = []
    remaining = limit - len(project['centers']) - sum(len(g['centers']) for g in project['contour_groups'])
    remaining -= sum(len(g['centers']) for g in project.get('fill_groups', []))
    for _, item in paths(project):
        options = item['punch']
        old = unchanged.get(options['id'])
        if old is not None and signature(item) == signature(old):
            options['centers'] = old['punch']['centers']
            remaining -= len(options['centers'])
        else:
            pending.append(item)
    if remaining < 0:
        raise ValueError('Лимит проекта — 10 000 центров.')
    for item in pending:
        options = item['punch']
        options['centers'] = sample(item['curve'], options, remaining)
        remaining -= len(options['centers'])


def start_after_edit(before, after):
    if 'punch' not in after or not after['curve']['closed']:
        return
    old, new = before['curve']['nodes'], after['curve']['nodes']
    start = before['punch']['start']
    if len(old) != len(new):
        after['punch']['start'] = (new.index(old[start]) if old[start] in new else
                                   min(range(len(new)), key=lambda i: math.dist(new[i], old[start])))


def offset_shapes(curve, distance):
    if not math.isfinite(distance) or not distance:
        raise ValueError('Укажите конечный ненулевой отступ.')
    points = curves.flatten(curve)
    if len(points) < 2:
        raise ValueError('Линия слишком коротка для построения отступа.')
    if not curve['closed'] and distance < 0:
        raise ValueError('Для открытой линии укажите положительное расстояние до каждой стороны.')

    def parts(geometry):
        if geometry.is_empty:
            return
        if hasattr(geometry, 'geoms'):
            for child in geometry.geoms:
                yield from parts(child)
        else:
            yield geometry

    source = Polygon(points) if curve['closed'] else LineString(points)
    messages = []
    if not source.is_valid or not source.is_simple:
        messages.append('Исходная геометрия: ' + (explain_validity(source) if not source.is_valid else 'самопересечение'))
    corrected = shapely.make_valid(source) if not source.is_valid else source
    result = []
    for fragment in parts(corrected):
        if fragment.geom_type not in ('Polygon', 'LineString', 'LinearRing'):
            continue
        generated = fragment.buffer(distance, quad_segs=24, cap_style='round')
        for area in parts(generated):
            if area.geom_type == 'Polygon':
                result.extend((list(ring.coords)[:-1], True) for ring in [area.exterior, *area.interiors])
            elif hasattr(area, 'coords'):
                result.append((list(area.coords), False))
    if not result:
        raise ValueError('Отступ не вернул геометрию: область исчезла либо у линии нет длины.')
    if len(result) > 1:
        messages.append(f'Результат содержит {len(result)} отдельных колец/участков.')
    return result, messages
