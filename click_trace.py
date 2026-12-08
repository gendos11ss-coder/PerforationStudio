# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Interpolate click positions using the contour editor's exact segments."""
import math

import curve_path as path


def round_nodes(curve):
    return set(curve.get('round_nodes', curve['smooth']))


def interpolate(curve, rounds, *, affected=None):
    nodes, closed = curve['nodes'], curve['closed']
    count = len(nodes)
    size = count - int(not closed) if count else 0
    segments = curve['segments'].copy() if affected is not None else [None] * size
    affected = set(range(size)) if affected is None else affected

    def control(index, chord, incoming):
        direction = chord
        if index in rounds:
            opposite = (index if incoming else index - 1) % count
            if opposite < size and opposite not in affected:
                span = segments[opposite]
                if span['type'] == 'cubic':
                    handle = span['c1' if incoming else 'c2']
                    direction = tuple((b-a) * (1 if incoming else -1)
                                      for a, b in zip(nodes[index], handle))
            elif closed or 0 < index < count-1:
                before, at, after = nodes[index-1], nodes[index], nodes[(index+1) % count]
                u = math.dist(before, at)
                v = math.dist(at, after)
                if u and v:
                    direction = tuple((b-a)/u + (c-b)/v for a, b, c in zip(before, at, after))
        norm = math.hypot(*direction)
        arm = math.hypot(*chord)/3/norm if norm > path.EPS else 0
        return [a + (-1 if incoming else 1)*arm*d for a, d in zip(nodes[index], direction)]

    for i in sorted(affected):
        j = (i+1) % count
        chord = tuple(b-a for a, b in zip(nodes[i], nodes[j]))
        segments[i] = (dict(type='cubic', c1=control(i, chord, False), c2=control(j, chord, True))
                       if j in rounds and math.hypot(*chord) >= path.EPS else dict(type='line'))
    smooth = [j for j in sorted(rounds) if (closed or 0 < j < count-1)
              and segments[j-1]['type'] == segments[j]['type'] == 'cubic']
    return dict(curve, segments=segments, smooth=smooth, round_nodes=sorted(rounds))


def add_click(curve, point, rounded):
    candidate = path.append_section(curve, point, check=False)
    rounds = round_nodes(curve)
    if rounded:
        rounds.add(len(candidate['nodes'])-1)
    size = len(candidate['segments'])
    start = max(0, size - (2 if 'round_nodes' in curve else 1))
    return interpolate(candidate, rounds, affected=set(range(start, size)))


def finish_clicks(curve):
    if len({tuple(p) for p in curve['nodes']}) < 3:
        raise ValueError('Для замыкания нужны как минимум три различных узла.')
    candidate = dict(curve, closed=True, nodes=curve["nodes"][:], segments=curve["segments"][:])
    if candidate["nodes"][0] == candidate["nodes"][-1]:
        candidate["nodes"].pop()
    else:
        candidate["segments"].append(dict(type="line"))
    rounds = round_nodes(curve)
    rounds.discard(len(candidate['nodes']))
    last = len(candidate['segments'])-1
    return interpolate(candidate, rounds, affected={0, last-1, last})


def toggle_nodes(curve, selected):
    count = len(curve['nodes'])
    size = len(curve['segments'])
    affected = {section for i in selected for section in (i, (i-1) % count) if section < size}
    return interpolate(curve, round_nodes(curve) ^ selected, affected=affected)
