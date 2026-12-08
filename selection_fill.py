# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Fill explicitly selected contours without assigning project roles."""
from copy import deepcopy
import math

import shapely
from shapely.geometry import Polygon

import curve_path as curves
import studio
from punch_program import checkpoint


def name(i):
    return f'Контур {i+1}'


def regions(project, targets, exclusions):
    polygons, issues = {}, {}
    for i in sorted(set(targets) | set(exclusions)):
        item = project['paths'][i]
        curve = item['curve']
        if 'punch' in item or not curve['closed']:
            issues[i] = 'нужен замкнутый геометрический контур'
            continue
        try:
            polygons[i] = Polygon(curves.checked_points(curve))
        except ValueError as exc:
            issues[i] = str(exc)
    if issues:
        return [], issues
    used = set()
    result = []
    for i in sorted(targets):
        shell = polygons[i]
        holes = [j for j in exclusions if shell.covers(polygons[j]) and not shell.equals(polygons[j])]
        used.update(holes)
        if holes:
            shell = shell.difference(shapely.union_all([polygons[j] for j in holes]))
        if shell.is_empty or not shell.is_valid:
            issues[i] = 'исключения оставили пустую или некорректную область'
        else:
            result.append((i,shell))
    for j in set(exclusions) - used:
        issues[j] = 'исключение должно целиком лежать внутри выбранного контура'
    return result, issues


def config(values):
    px,py,sx,sy,clearance,stagger,diameter,angle = map(float, values)
    if stagger not in (0,1) or not 0 < diameter <= 100 or not math.isfinite(angle):
        raise ValueError('Проверьте тип сетки, диаметр до 100 мм и конечный угол.')
    rad = math.radians(angle % 360)
    c,s = math.cos(rad),math.sin(rad)
    return dict(px=px,py=py,sx=sx,sy=sy,clearance=clearance,stagger=bool(stagger),
                frame=[c,-s,s,c,0,0],angle=angle), diameter


def calculate(areas, settings, diameter, available, stop=None, report=None):
    groups, seen, clashes = [], {}, set()
    geometry = [polygon for _,polygon in areas]
    tree = shapely.STRtree(geometry)
    overlaps = []
    for j,(index,region) in enumerate(areas):
        checkpoint(stop)
        for k in sorted(tree.query(region,predicate='intersects')):
            if k < j and region.intersection(geometry[k]).area > 1e-8:
                overlaps.append((areas[k][0],index))
        centers = studio.generate(region,settings,stop,limit=available)
        available -= len(centers)
        for x,y in centers:
            key = round(x,8),round(y,8)
            previous = seen.setdefault(key,index)
            if previous != index:
                clashes.add((previous,index))
        groups.append(dict(name=name(index),diameter=diameter,config=deepcopy(settings),centers=centers))
        if report:
            report(f'{j+1}/{len(areas)}',f'{name(index)} · {len(centers)}')
    return groups, overlaps, sorted(clashes)
