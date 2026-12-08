# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Shared analytic curves and flattening. All coordinates are in millimetres."""
import math


def lerp(a, b, t):
    return tuple(x+(y-x)*t for x,y in zip(a,b))


def subtract(a, b):
    return tuple(x-y for x,y in zip(a,b))


def projection(point, a, b):
    dx,dy = subtract(b,a)
    length = dx*dx+dy*dy
    return max(0.,min(1.,((point[0]-a[0])*dx+(point[1]-a[1])*dy)/length)) if length else 0.


def split_cubic(points, t):
    a,b,c,d = points
    ab,bc,cd = lerp(a,b,t),lerp(b,c,t),lerp(c,d,t)
    u,v = lerp(ab,bc,t),lerp(bc,cd,t)
    middle = lerp(u,v,t)
    return (a,ab,u,middle),(middle,v,cd,d)


def sample_cubic(points, tolerance=.1, start=0., end=1., depth=0):
    a,b,c,d = points
    if max(math.dist(p,lerp(a,d,projection(p,a,d))) for p in (b,c)) <= tolerance:
        yield end,d
        return
    if depth == 28:
        raise ValueError('Не удалось аппроксимировать кривую с заданной точностью.')
    left,right = split_cubic(points,.5)
    middle = (start+end)/2
    yield from sample_cubic(left,tolerance,start,middle,depth+1)
    yield from sample_cubic(right,tolerance,middle,end,depth+1)


def arc_through(a,b,point):
    """Bulge for an arc from a to b through the supplied intermediate point."""
    u,v=subtract(a,point),subtract(b,point)
    cross=u[0]*v[1]-u[1]*v[0]
    if abs(cross)<=1e-9*max(1,math.hypot(*u)*math.hypot(*v)):
        raise ValueError('Точки дуги должны быть различными и не лежать на одной прямой.')
    angle=math.atan2(abs(cross),sum(x*y for x,y in zip(u,v)))
    return math.copysign(math.tan((math.pi-angle)/2),-cross)


def arc_center(a,b,center,side=None):
    u,v=subtract(a,center),subtract(b,center)
    radius=math.hypot(*u)
    if not radius or not math.isclose(radius,math.hypot(*v),abs_tol=1e-6) or math.dist(a,b)<1e-8:
        raise ValueError('Концы дуги должны быть различны и равноудалены от центра.')
    angle=math.atan2(u[0]*v[1]-u[1]*v[0],sum(x*y for x,y in zip(u,v)))
    if side is not None and angle*side<0:angle+=math.copysign(math.tau,side)
    return math.tan(angle/4)


def arc_geometry(a,b,bulge):
    dx,dy=subtract(b,a)
    offset=(1/bulge-bulge)/4
    x,y=lerp(a,b,.5)
    center=(x-dy*offset,y+dx*offset)
    return center,math.dist(a,center),math.atan2(a[1]-center[1],a[0]-center[0]),4*math.atan(bulge)


def sample_arc(a,b,bulge,tolerance):
    if math.dist(a,b)<1e-8:raise ValueError('Концы дуги совпадают.')
    if math.dist(a,b)*abs(bulge)/2<=tolerance:
        yield 1.,b
        return
    radius = math.dist(a,b)*(1+bulge*bulge)/(4*abs(bulge))
    sweep = 4*math.atan(bulge)
    step=4*math.asin(math.sqrt(min(.5,tolerance/(2*radius))))
    if not step or abs(sweep)/step>100000:
        raise ValueError('Дуга слишком велика для аппроксимации с заданной точностью.')
    count=max(1,math.ceil(abs(sweep)/step))
    for i in range(1,count):
        yield i/count,arc_at(a,b,bulge,i/count)
    yield 1.,b


def arc_at(a, b, bulge, t):
    """Evaluate in chord coordinates to avoid cancellation near a straight line."""
    if not bulge or t == 0 or t == 1:
        return lerp(a, b, t)
    half = 2*math.atan(bulge)
    dx, dy = subtract(b, a)
    x = .5 + math.sin((2*t-1)*half)/(2*math.sin(half))
    y = -math.sin(t*half)*math.sin((1-t)*half)/math.sin(half)
    return a[0]+dx*x-dy*y, a[1]+dy*x+dx*y


def split_bulge(bulge,t):
    angle = math.atan(bulge)
    return math.tan(t*angle), math.tan((1-t)*angle)


def arc_cubic_error(chord, bulge):
    """Maximum radial error of the standard tangent cubic for a sweep <= pi."""
    b = abs(bulge)
    squared = 4*b**6/(27*(1+b*b)**2)
    return chord*b**5/(27*(1+b*b)*(math.sqrt(1+squared)+1))


def arc_cubic_count(chord, bulge, tolerance=.1):
    angle = abs(math.atan(bulge))
    for count in range(max(1,math.ceil(4*angle/math.pi)),4097):
        small = math.tan(angle/count)
        # The subarc chord is the original chord times a ratio of sines.
        size = chord*math.sin(2*angle/count)/math.sin(2*angle) if angle else chord
        if arc_cubic_error(size,small) <= tolerance-1e-6:
            return count
    raise ValueError('Для дуги нужно слишком много участков Безье.')


def nearest_arc(a, b, bulge, q):
    if abs(bulge) < 1e-8:
        return projection(q, a, b)
    center, _, start, sweep = arc_geometry(a, b, bulge)
    angle = math.atan2(q[1]-center[1], q[0]-center[0])
    relative = ((angle-start)*math.copysign(1, sweep)) % math.tau
    candidates = [0., 1.]
    if relative <= abs(sweep):
        candidates.append(relative/abs(sweep))
    return min(candidates, key=lambda t: math.dist(arc_at(a,b,bulge,t), q))


def cubic_at(points, t):
    return split_cubic(points, t)[0][-1]


def nearest_cubic(points, q):
    """The extrema of squared distance are the real roots of a quintic."""
    from numpy.polynomial import Polynomial
    a,b,c,d = (subtract(p, q) for p in points)
    axes = tuple(Polynomial((a[i], 3*(b[i]-a[i]), 3*(a[i]-2*b[i]+c[i]),
                             d[i]-a[i]+3*(b[i]-c[i]))) for i in range(2))
    stationary = sum(axis*axis.deriv() for axis in axes).trim()
    candidates = [0., 1.]
    candidates.extend(float(t.real) for t in stationary.roots() if abs(t.imag) < 1e-7 and 0 < t.real < 1)
    return min(candidates, key=lambda t: math.dist(cubic_at(points,t), q))


def cubic_loop(points):
    """Detect an ordinary cubic self-intersection from the two parameters."""
    p,q,r,s = points
    a = tuple(z-x+3*(y-w) for x,y,w,z in zip(p,q,r,s))
    b = tuple(3*(x-2*y+z) for x,y,z in zip(p,q,r))
    c = tuple(3*(y-x) for x,y in zip(p,q))
    cross = lambda u,v: u[0]*v[1]-u[1]*v[0]
    divisor = cross(a,b)
    if abs(divisor) <= 1e-14*math.hypot(*a)*math.hypot(*b):
        return False
    total = cross(c,a)/divisor
    combined = cross(b,c)/divisor
    discriminant = 4*combined-3*total*total
    if discriminant <= 0:
        return False
    radius = math.sqrt(discriminant)
    return 0 <= (total-radius)/2 < (total+radius)/2 <= 1


