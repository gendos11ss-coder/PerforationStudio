# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Sampling and DXF exchange for a single source contour, in millimetres."""
from bisect import bisect_right
import math

import curve_path as curves
from curve_geometry import arc_at, cubic_at, lerp, split_cubic
from punch_program import checkpoint

TOLERANCE = .001


def source_curve(project, index):
    item = project["paths"][index]
    if item["role"] != "outer" or not item["curve"]["closed"]:
        raise ValueError("Выберите исходный замкнутый внешний контур.")
    return item["curve"]


def cubic_pieces(control, budget, cancel, start=0., end=1., depth=0):
    checkpoint(cancel)
    a, b, c, d = control
    chord = math.dist(a, d)
    excess = math.fsum((math.dist(a, b), math.dist(b, c), math.dist(c, d))) - chord
    deviation = max(math.dist(b, lerp(a, d, 1/3)), math.dist(c, lerp(a, d, 2/3)))
    if excess <= budget and deviation <= TOLERANCE:
        yield start, end, d, chord
        return
    if depth >= 28:
        raise ValueError("Кривая слишком сложна для допуска 0,001 мм.")
    left, right = split_cubic(control, .5)
    mid = (start + end) / 2
    yield from cubic_pieces(left, budget / 2, cancel, start, mid, depth + 1)
    yield from cubic_pieces(right, budget / 2, cancel, mid, end, depth + 1)


def pieces(curve, cancel):
    budget = TOLERANCE / max(1, sum(s["type"] == "cubic" for s in curve["segments"]))
    count = 0
    for i, segment in enumerate(curve["segments"]):
        checkpoint(cancel)
        a, b = curves.ends(curve, i)
        kind = segment["type"]
        bulge = segment.get("bulge", 0.)
        if kind == "cubic":
            control = (a, segment["c1"], segment["c2"], b)
            for start, end, point, length in cubic_pieces(control, budget, cancel):
                count += 1
                if count >= curves.MAX_SAMPLES:
                    raise ValueError("Слишком много участков аппроксимации контура.")
                yield length, point, 0., (kind, control, start, end)
        else:
            length = math.dist(a, b)
            if bulge:
                length *= (1 + bulge * bulge) * abs(math.atan(bulge) / bulge)
            count += 1
            if count >= curves.MAX_SAMPLES:
                raise ValueError("Слишком много участков контура.")
            yield length, b, bulge, (kind, a, b, bulge)


def contour_group(curve, step, mode, start_node, reverse, available, cancel=None):
    if not math.isfinite(step) or step <= 0:
        raise ValueError("Укажите положительный конечный шаг в миллиметрах.")
    if mode not in ("uniform", "exact") or not 0 <= start_node < len(curve["nodes"]):
        raise ValueError("Проверьте режим и номер начального узла.")
    if not curve["closed"]:
        raise ValueError("Контур должен быть замкнут.")
    checkpoint(cancel)
    curves.checked_points(curve, cancel=cancel)
    cumulative = [0.]
    # Rotate only the segment order; the underlying geometry stays intact.
    rotated = dict(curve, nodes=curve["nodes"][start_node:] + curve["nodes"][:start_node],
                   segments=curve["segments"][start_node:] + curve["segments"][:start_node])
    sections = []
    for length, _, _, evaluator in pieces(rotated, cancel):
        if length > 0:
            cumulative.append(cumulative[-1] + length)
            sections.append(evaluator)
    length = cumulative[-1]
    ratio = length / step
    if available < 1 or not math.isfinite(ratio) or ratio > available + 1:
        raise ValueError("В проекте будет больше 10 000 центров. Увеличьте шаг.")
    if mode == "uniform":
        count = min((max(1, math.floor(ratio)), max(1, math.ceil(ratio))),
                    key=lambda n: abs(length / n - step))
        actual = closure = length / count
    else:
        closest = round(ratio)
        count = closest if closest > 0 and math.isclose(ratio, closest, rel_tol=0, abs_tol=1e-10) else math.ceil(ratio)
        actual = step
        closure = length - (count - 1) * step
    if count > available:
        raise ValueError(f"Группа содержит {count} центров, доступно {available}. Лимит проекта — 10 000.")
    points = [list(curve["nodes"][start_node])]
    for i in range(1, count):
        if i % 128 == 0:
            checkpoint(cancel)
        position = length - i * actual if reverse else i * actual
        j = min(len(sections) - 1, bisect_right(cumulative, position) - 1)
        t = (position - cumulative[j]) / (cumulative[j + 1] - cumulative[j])
        kind, a, b, c = sections[j]
        point = cubic_at(a, b + (c - b) * t) if kind == "cubic" else (
            arc_at(a, b, c, t) if c else lerp(a, b, t))
        points.append(list(point))
    checkpoint(cancel)
    return dict(centers=points, mode=mode, start_node=start_node, reverse=reverse,
                requested_step=step, actual_step=actual, closure=closure, route="contour")


def dxf_data(curve, cancel=None):
    if not curve["closed"]:
        raise ValueError("Контур должен быть замкнут.")
    checkpoint(cancel)
    curves.checked_points(curve, cancel=cancel)
    vertices = []
    point = curve["nodes"][0]
    for _, end, bulge, _ in pieces(curve, cancel):
        vertices.append((point, bulge))
        point = end
    pairs = [(0,"SECTION"), (2,"HEADER"), (9,"$ACADVER"), (1,"AC1015"),
             (9,"$INSUNITS"), (70,4), (0,"ENDSEC"), (0,"SECTION"), (2,"ENTITIES"),
             (0,"LWPOLYLINE"), (100,"AcDbEntity"), (8,"0"), (100,"AcDbPolyline"),
             (90,len(vertices)), (70,1)]
    for i, ((x, y), bulge) in enumerate(vertices):
        if i % 1024 == 0:
            checkpoint(cancel)
        pairs.extend(((10,repr(float(x))), (20,repr(float(y)))))
        if bulge:
            pairs.append((42,repr(float(bulge))))
    pairs.extend(((0,"ENDSEC"), (0,"EOF")))
    return "".join(f"{code}\r\n{value}\r\n" for code, value in pairs).encode("ascii")
