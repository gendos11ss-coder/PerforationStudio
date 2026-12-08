# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Bounded deterministic open-path search for KnifePattern perforation."""
from collections import Counter
from dataclasses import dataclass
from itertools import islice, permutations
import math
from time import perf_counter

import numpy as np

from punch_program import TRAVEL, nearest_points

MAX_OPTIMIZED = 10000
LIMIT_ERROR = 'Оптимизированный маршрут доступен для 1–10 000 центров.'
NEIGHBORS = 24


def score(route):
    legs = [math.dist(a, b) for a, b in zip(route, route[1:])]
    travels = [length for length in legs if length > TRAVEL]
    return len(travels), math.fsum(travels), math.fsum(legs)


@dataclass
class SearchResult:
    route: list
    baseline: tuple
    best: tuple
    variants: int
    seconds: float
    stopped: bool
    cancelled: bool
    next_variant: int


def distance_rows(points, stopped):
    """Exact bounded neighbors with the original distance and index tie order."""
    count = min(NEIGHBORS, len(points) - 1)
    leaves = []

    def split(indices):
        coords = points[indices]
        low, high = coords.min(axis=0), coords.max(axis=0)
        if len(indices) < 2 * (count + 1):
            leaves.append((indices, low, high))
            return
        axis = int(np.argmax(high - low))
        order = indices[np.argsort(coords[:, axis], kind='stable')]
        middle = len(order) // 2
        split(order[:middle])
        split(order[middle:])

    split(np.arange(len(points)))
    lows, highs = np.asarray([leaf[1:] for leaf in leaves]).transpose(1, 0, 2)
    rows = [None] * len(points)
    for indices, low, high in leaves:
        if stopped():
            return None
        block = points[indices]
        delta = block[:, None, :] - block
        local = np.hypot(delta[:, :, 0], delta[:, :, 1])
        radius = np.partition(local, count, axis=1)[:, count].max()
        gap = np.maximum(0, np.maximum(low - highs, lows - high))
        # Adjust the bound outward so boundary ties remain eligible.
        eligible = np.hypot(gap[:, 0], gap[:, 1]) <= np.nextafter(radius, np.inf)
        candidates = np.sort(np.concatenate([leaf[0] for leaf, use in zip(leaves, eligible) if use]))
        with_self = np.searchsorted(candidates, indices)
        delta = block[:, None, :] - points[candidates]
        distance = np.hypot(delta[:, :, 0], delta[:, :, 1])
        distance[np.arange(len(indices)), with_self] = np.inf
        cutoff = np.partition(distance, count - 1, axis=1)[:, count - 1]
        for i, index in enumerate(indices):
            chosen = np.flatnonzero(distance[i] <= cutoff[i])
            order = np.argsort(distance[i, chosen], kind='stable')[:count]
            rows[index] = candidates[chosen[order]].tolist()
    return rows


def indexed_nearest(copies, stopped=None, progress=None, start=None):
    """Expand each coordinate into its distinct input indices."""
    coords = nearest_points(list(copies), stopped, progress, start=start)
    return [index for point in coords for index in copies[point]]

def join_chains(points, short_rows, variant, stopped):
    """Join short edges at available endpoints, with no cycles."""
    n = len(points)
    links = [[] for _ in points]
    parent = list(range(n))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    density = list(map(len, short_rows)) if variant % 2 else None
    edges = []
    for i, row in enumerate(short_rows):
        if i % 128 == 0 and stopped():
            return None
        for j, length in row:
            # Alternate distance priority with sparse-endpoint priority.
            priority = length if density is None else density[i] + density[j]
            edges.append((priority, length, i, j))
    edges.sort()
    for index, (_, _, i, j) in enumerate(edges):
        if index % 256 == 0 and stopped():
            return None
        if len(links[i]) < 2 and len(links[j]) < 2:
            a, b = root(i), root(j)
            if a != b:
                parent[a] = b
                links[i].append(j)
                links[j].append(i)

    chains = {}
    for i, adj in enumerate(links):
        if len(adj) < 2 and root(i) not in chains:
            chain = []
            previous, current = -1, i
            while current != -1:
                chain.append(current)
                previous, current = current, next((j for j in links[current] if j != previous), -1)
            chains[root(i)] = chain
    paths = list(chains.values())
    coords = np.asarray(points)
    endpoints = coords[[p for chain in paths for p in (chain[0], chain[-1])]]
    available = np.ones(len(endpoints), dtype=bool)
    chosen = (variant // 2) % len(endpoints)
    route = []
    for _ in paths:
        if stopped():
            return None
        index, reverse = divmod(chosen, 2)
        chain = paths[index]
        route.extend(reversed(chain) if reverse else chain)
        available[2 * index:2 * index + 2] = False
        delta = endpoints - coords[route[-1]]
        chosen = int(np.argmin(np.where(available, np.hypot(delta[:, 0], delta[:, 1]), np.inf)))
    return route


def improve(points, route, weighted_rows, stopped):
    """Reverse subpaths when their two boundary edges improve the objective."""
    size = len(route)
    positions = [0] * size
    for i, point in enumerate(route):
        positions[point] = i
    dist = math.dist
    legs = [0.] + [dist(points[a], points[b]) for a, b in zip(route, route[1:])] + [0.]
    long = [length > TRAVEL for length in legs]

    for i, first in enumerate(route):
        if stopped():
            return False
        before = route[i - 1] if i else None
        if i:
            endpoint = dist(points[before], points[route[-1]])
            choices = [(size - 1, endpoint)]
            choices.extend((positions[node], length) for node, length in weighted_rows[before])
        else:
            choices = [(size - 1, 0.)]
            choices.extend((positions[node] - 1, 0.) for node, _ in weighted_rows[first])
        begin = legs[i]
        begin_long = long[i]
        begin_travel = begin if begin_long else 0.
        best, end = (0, 0., 0.), i
        for j, left in choices:
            if j <= i:
                continue
            left_long = left > TRAVEL
            old_long = long[j + 1]
            count = left_long - begin_long - old_long
            if count > best[0]:
                continue
            right = dist(points[first], points[route[j + 1]]) if j + 1 < size else 0.
            right_long = right > TRAVEL
            old = legs[j + 1]
            change = (count + right_long,
                      (left if left_long else 0.) + (right if right_long else 0.)
                      - begin_travel - (old if old_long else 0.),
                      left + right - begin - old)
            if change < best or change == best and j < end:
                best, end = change, j
                boundaries = left, right, left_long, right_long
        if end != i:
            route[i:end + 1] = reversed(route[i:end + 1])
            legs[i + 1:end + 1] = reversed(legs[i + 1:end + 1])
            long[i + 1:end + 1] = reversed(long[i + 1:end + 1])
            legs[i], legs[end + 1], long[i], long[end + 1] = boundaries
            for j in range(i, end + 1):
                positions[route[j]] = j
    return True

def optimize(points, max_variants=12, seconds=5., cancel=None, progress=None, previous=None):
    if not 1 <= len(points) <= MAX_OPTIMIZED:
        raise ValueError(LIMIT_ERROR)
    if type(max_variants) is not int or max_variants < 1 or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError('Укажите положительные число вариантов и время поиска.')
    start = perf_counter()
    points = sorted(map(tuple, points))
    copies = {}
    for i, point in enumerate(points):
        copies.setdefault(point, []).append(i)

    def stopped():
        return (cancel is not None and cancel()) or perf_counter() - start >= seconds

    def coordinates(indices):
        return [points[i] for i in indices]

    def publish():
        if progress:
            count, travel, total = best_score
            progress(f'варианты {variants}/{max_variants}', f'лучший маршрут: {count} переездов',
                     f'{travel:.2f} мм переездов', f'{total:.2f} мм между центрами')

    # The complete nearest-neighbor candidate is mandatory even on a short deadline.
    try:
        baseline = indexed_nearest(copies, cancel, (
            (lambda n: progress(f'базовый маршрут {n}/{len(copies)}')) if progress else None))
    except ValueError:
        if cancel and cancel():
            return SearchResult([], (), (), 0, perf_counter() - start, True, True, 0)
        raise
    best = coordinates(baseline)
    before = best_score = score(best)
    best_indices = baseline
    offset = variants = 0

    if previous is not None and Counter(map(tuple, previous.route)) == Counter(points):
        offset = previous.next_variant
        value = score(previous.route)
        if value <= best_score:
            used = Counter()
            best_indices = []
            for point in map(tuple, previous.route):
                best_indices.append(copies[point][used[point]])
                used[point] += 1
            best, best_score = coordinates(best_indices), value

    def consider(indices):
        nonlocal best, best_score, best_indices
        candidate = coordinates(indices)
        value = score(candidate)
        if value < best_score:
            best, best_score, best_indices = candidate, value, list(indices)

    publish()
    if len(points) <= 8:
        candidates = islice(permutations(range(len(points))), offset, offset + max_variants)
        for candidate in candidates:
            if stopped():
                break
            consider(candidate)
            variants += 1
            if variants % 128 == 0:
                publish()
    elif not stopped():
        neighbors = distance_rows(np.asarray(points), stopped)
        weighted_rows, short_rows = [], []
        if neighbors is not None:
            for i, row in enumerate(neighbors):
                if i % 128 == 0 and stopped():
                    break
                weighted = [(j, math.dist(points[i], points[j])) for j in row]
                weighted_rows.append(weighted)
                # The chain generator historically stops at the first long edge.
                short = []
                for item in weighted:
                    if item[1] > TRAVEL:
                        break
                    short.append(item)
                short_rows.append(short)
        while neighbors is not None and variants < max_variants and not stopped():
            variant = offset + variants
            family = variant % 5
            if family < 2:
                trial = best_indices[:] if family == 0 else best_indices[::-1]
            elif family == 4:
                start_point = points[(len(points)//2 + 997*(variant//5)) % len(points)]
                try:
                    trial = indexed_nearest(copies, stopped, start=start_point)
                except ValueError:
                    if stopped():
                        break
                    raise
            else:
                trial = join_chains(points, short_rows, 2*(variant//5) + family-2, stopped)
                if trial is None:
                    break
            consider(trial)
            if not improve(points, trial, weighted_rows, stopped):
                break
            consider(trial)
            variants += 1
            publish()
    cancelled = bool(cancel and cancel())
    return SearchResult(best, before, best_score, variants, perf_counter() - start,
                        stopped(), cancelled, offset + variants)
