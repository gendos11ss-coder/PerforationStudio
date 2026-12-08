# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Independent DST and DXF readers for the SelectionFill checks."""
import math

def rejects(function):
    try:
        function()
    except ValueError:
        return
    raise AssertionError('Expected rejection')


def read_dst(data):
    assert len(data) >= 515 and (len(data)-512)%3 == 0
    assert data[-3:] == bytes((0,0,243))
    header = dict(line.split(':',1) for line in data[:512].split(b'\x1a')[0].decode('ascii').splitlines() if ':' in line)
    records = []
    x = y = 0
    for i in range(512,len(data)-3,3):
        a,b,c = data[i:i+3]
        assert c&3 == 3 and c != 243
        signed = lambda byte,p,n: int(bool(byte&p))-int(bool(byte&n))
        dx = signed(a,1,2)+3*signed(b,1,2)+9*signed(a,4,8)+27*signed(b,4,8)+81*signed(c,4,8)
        dy = signed(a,128,64)+3*signed(b,128,64)+9*signed(a,32,16)+27*signed(b,32,16)+81*signed(c,32,16)
        x,y = x+dx,y+dy
        records.append((c&192,x,y,dx,dy))
    return header,records


def check_dst(data, points, origin):
    header,records = read_dst(data)
    assert len(records) == int(header['ST']) and int(header['CO']) == 1
    assert records[0][0] == 128 and records[-1][:3] == (128,0,0)
    assert all(k in (0,128) and max(abs(x),abs(y)) <= 121 for k,_,_,x,y in records)
    punches = [(x,y) for k,x,y,_,_ in records if k == 0]
    assert punches == [(round((x-origin[0])*10),round((y-origin[1])*10)) for x,y in points]
    return records


def independent_dxf(data):
    lines = data.decode('ascii').splitlines()
    pairs = [(int(k), v) for k,v in zip(lines[::2],lines[1::2])]
    j = pairs.index((9,'$INSUNITS'))
    assert pairs[j+1] == (70,'4')
    begin = pairs.index((2,'ENTITIES')) + 1
    end = pairs.index((0,'ENDSEC'), begin)
    block = pairs[begin:end]
    assert [v for k,v in block if k == 0] == ['LWPOLYLINE']
    assert int(next(v for k,v in block if k == 70)) & 1
    vertices = []
    for k,v in block:
        if k == 10:
            vertices.append([float(v), None, 0.])
        elif k == 20:
            vertices[-1][1] = float(v)
        elif k == 42:
            vertices[-1][2] = float(v)
    assert len(vertices) == int(next(v for k,v in block if k == 90))
    samples = []
    for (x,y,bulge), (u,v,_) in zip(vertices,vertices[1:]+vertices[:1]):
        samples.append((x,y))
        if bulge:
            cx = (x+u)/2 - (v-y)*(1-bulge**2)/(4*bulge)
            cy = (y+v)/2 + (u-x)*(1-bulge**2)/(4*bulge)
            radius = math.hypot(x-cx,y-cy)
            start = math.atan2(y-cy,x-cx)
            sweep = 4*math.atan(bulge)
            samples.extend((cx+radius*math.cos(start+sweep*i/360), cy+radius*math.sin(start+sweep*i/360))
                           for i in range(1,360))
    return vertices, samples


