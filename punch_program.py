# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
import math

TRAVEL = 12.6


class DstCollision(ValueError):
    pass

def checkpoint(cancel):
    if cancel and cancel():
        raise ValueError('Операция отменена.')


class Node:
    """Balanced spatial tree with live subtree counts and deterministic ties."""
    __slots__ = ('point', 'bounds', 'children', 'parent', 'live', 'active')

    def __init__(self, points, axis=0, parent=None, cancel=None):
        if len(points)>=512:
            checkpoint(cancel)
        points.sort(key=lambda p: (p[axis], p[1-axis]))
        mid = len(points)//2
        self.point = points[mid]
        self.parent = parent
        self.children = tuple(Node(group, 1-axis, self, cancel) if group else None
                              for group in (points[:mid], points[mid+1:]))
        self.live = len(points)
        self.active = True
        self.update_bounds()

    def update_bounds(self):
        first, second = self.children
        a = first.bounds if first and first.live else None
        b = second.bounds if second and second.live else None
        if a is None:
            a, b = b, None
        if a is not None and b is not None:
            a = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
        if self.active:
            x, y = self.point
            a = (x, y, x, y) if a is None else (
                min(a[0], x), min(a[1], y), max(a[2], x), max(a[3], y))
        if a is not None:
            self.bounds = a

    def distance(self, x, y):
        a, b, c, d = self.bounds
        dx = a-x if x<a else x-c if x>c else 0
        dy = b-y if y<b else y-d if y>d else 0
        return dx*dx+dy*dy

    def take(self, origin):
        x, y = origin
        best = math.inf
        found = None

        def visit(node):
            nonlocal best, found
            if node.active:
                a, b = node.point
                dx,dy = x-a,y-b
                distance = dx*dx+dy*dy
                if distance < best or (distance==best and node.point<found.point):
                    best, found = distance, node
            first,second = node.children
            a = first.distance(x,y) if first and first.live else math.inf
            b = second.distance(x,y) if second and second.live else math.inf
            if a>b:
                first,second,a,b = second,first,b,a
            if a <= best and a != math.inf:
                visit(first)
                if b <= best:
                    visit(second)

        visit(self)
        point = found.point
        found.active = False
        while found is not None:
            found.live -= 1
            a,b,c,d = found.bounds
            if point[0] in (a,c) or point[1] in (b,d):
                found.update_bounds()
            found = found.parent
        return point


def nearest_points(points, cancel=None, progress=None, *, start=None):
    tree = Node(points,cancel=cancel)
    current = start if start is not None else min(points)
    result = []
    while tree.live:
        if len(result)%128 == 0:
            checkpoint(cancel)
            if progress:
                progress(len(result))
        current = tree.take(current)
        result.append(current)
    return result


def is_travel(a, b):
    return math.dist(a, b) > TRAVEL


# (byte, positive bit, negative bit) in balanced ternary weight order.
X_BITS = ((0,1,2), (1,1,2), (0,4,8), (1,4,8), (2,4,8))
Y_BITS = ((0,128,64), (1,128,64), (0,32,16), (1,32,16), (2,32,16))


def dst_record(dx, dy, jump=False):
    if max(abs(dx), abs(dy)) > 121:
        raise ValueError('Компонента перемещения превышает предел записи DST.')
    record = bytearray((0, 0, 131 if jump else 3))
    for value, bits in ((dx, X_BITS), (dy, Y_BITS)):
        for offset, positive, negative in bits:
            value, digit = divmod(value+1, 3)
            if digit != 1:
                record[offset] |= positive if digit == 2 else negative
    return record


def dst_data(points, origin, label, cancel=None, *, breaks=()):
    x0, y0 = origin
    records = bytearray()
    current = (0,0)
    bounds = [0,0,0,0]

    def emit(target, jump):
        nonlocal current
        x,y = target
        records.extend(dst_record(x-current[0], y-current[1], jump))
        current = target
        bounds[:] = min(bounds[0],x), min(bounds[1],y), max(bounds[2],x), max(bounds[3],y)

    def travel(target, force=False):
        dx,dy = target[0]-current[0], target[1]-current[1]
        count = (max(abs(dx), abs(dy))+120)//121
        if len(records)//3 + count > 9_999_999:
            raise ValueError('Превышен предел числа записей в заголовке DST.')
        if not count and force:
            emit(target, True)
        start = current
        for step in range(1,count+1):
            if step % 256 == 0:
                checkpoint(cancel)
            emit((start[0]+round(dx*step/count), start[1]+round(dy*step/count)), True)

    targets = []
    positions = {}
    for index, point in enumerate(points):
        if index%256 == 0:
            checkpoint(cancel)
        target = round((point[0]-x0)*10), round((point[1]-y0)*10)
        if max(map(abs,target)) > 99999:
            raise ValueError('Координаты относительно нуля превышают поле габаритов DST (9999,9 мм).')
        positions.setdefault(target, []).append(index + 1)
        targets.append(target)
    clashes = [f'({x/10:.1f}; {y/10:.1f}) мм: ' + ', '.join(map(str, indices))
               for (x,y), indices in positions.items() if len(indices) > 1]
    if clashes:
        raise DstCollision('Совпадения DST после округления до 0,1 мм. '
                           'Координаты от нуля и номера по маршруту:\n' + '\n'.join(clashes))
    previous = None
    for index, (point, target) in enumerate(zip(points, targets)):
        if index % 256 == 0:
            checkpoint(cancel)
        if previous is None or index in breaks or is_travel(previous, point):
            travel(target, force=True)
        elif max(abs(a-b) for a,b in zip(target,current)) > 121:
            # The geometric threshold is longer than the component limit.
            # Reserve the last encodable movement for the single real punch.
            emit(tuple(a - max(-121,min(121,a-b)) for a,b in zip(target,current)), True)
        emit(target, False)
        previous = point
    travel((0,0), force=True)
    count = len(records)//3
    if count > 9_999_999:
        raise ValueError('Превышен предел числа записей в заголовке DST.')
    left, bottom, right, top = bounds
    name = ''.join(c for c in label if c.isascii() and (c.isalnum() or c in '_+- '))[:16] or 'KNIFEPATTERN'
    # The reference program uses one color in the header, with no color-change records.
    # Header Y extents use screen axes, while the motion words use Y up.
    header = (f'LA:{name:<16}\rST:{count:7d}\rCO:  1\r'
              f'+X:{right:5d}\r-X:{-left:5d}\r+Y:{-bottom:5d}\r-Y:{top:5d}\r'
              'AX:+    0\rAY:+    0\rMX:+    0\rMY:+    0\rPD:******\r\x1a')
    return header.encode('ascii').ljust(512,b' ') + records + b'\x00\x00\xf3'


