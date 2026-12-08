# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Selection fill scenarios and fast re-grab on the real Tk event bindings."""
from copy import deepcopy
from pathlib import Path
import math
import sys
import time
from tempfile import TemporaryDirectory
import tkinter as tk
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import app
from format_checks import check_dst, independent_dxf, rejects
import contour_output
import selection_fill as fill
import studio
import workflow_geometry as w


def rectangle(a,b):
    x,y = a
    u,v = b
    return studio.obj(studio.polyline([(x,y),(u,y),(u,v),(x,v)],True))


def model(output_dir):
    p = studio.fresh()
    p['paths'] = [rectangle((0,0),(30,30)),rectangle((10,10),(20,20)),
                  rectangle((15,0),(45,30)),studio.obj(studio.polyline([(3,3),(7,3)])),
                  rectangle((50,0),(80,30))]
    config,diameter = fill.config((5,5,0,0,0,0,3,0))
    areas,issues = fill.regions(p,{0,1},())
    assert not issues and [a.area for _,a in areas] == [900,100]
    groups,overlaps,clashes = fill.calculate(areas,config,diameter,10000)
    assert overlaps == clashes == [(0,1)] and [len(g['centers']) for g in groups] == [25,1]
    areas,issues = fill.regions(p,{0},(1,))
    assert not issues and areas[0][1].area == 800
    assert len(areas[0][1].interiors) == 1
    assert 2 in fill.regions(p,{0},(2,))[1]
    assert 3 in fill.regions(p,{0,3},())[1]
    overlap,_ = fill.regions(p,{0,2},())
    assert fill.calculate(overlap,config,diameter,10000)[2]
    distinct,_ = fill.regions(p,{0,4},())
    rejects(lambda: fill.calculate(distinct,config,diameter,30))
    assert not studio.total_centers(p)
    rotated,diameter = fill.config((5,5,0,0,1,1,3,30))
    assert math.isclose(rotated['frame'][2],.5)
    groups,overlaps,clashes = fill.calculate(distinct,rotated,diameter,10000)
    assert len(groups) == 2 and not overlaps and not clashes
    p['fill_groups'] = groups
    p['version'] = 4
    path = output_dir.joinpath('selection-fill-dst.perfstudio.json')
    studio.save(path,p)
    p = studio.load(path)
    for i,group in enumerate(p['fill_groups']):
        data = studio.export_data(p,'GROUP',fill_group=i)
        points = studio.nearest_points(list(map(tuple,group['centers'])))
        check_dst(data,points,p['origin'])
    assert len(independent_dxf(contour_output.dxf_data(p['paths'][0]['curve']))[0]) == 4


def ui(output_dir):
    root = tk.Tk()
    errors = []
    root.report_callback_exception = lambda *args: errors.append(args)
    e = app.Studio(root)
    root.update()
    tick = 1000

    def send(event,point,state=0,step=500):
        nonlocal tick
        tick += step
        x,y = e.screen(point)
        e.canvas.event_generate(event,x=round(x),y=round(y),state=state,time=tick)
        root.update()
        assert not errors,errors

    def click(point,state=0,step=500):
        send('<ButtonPress-1>',point,state,step)
        send('<ButtonRelease-1>',point,state,30)

    def wait():
        end = time.perf_counter()+5
        while e.worker and time.perf_counter()<end:
            root.update()
            time.sleep(.005)
        assert not e.worker and not errors,errors

    try:
        # Keep the ordinary contours unassigned and select by mouse.
        sample = studio.load(ROOT/'examples'/'selection-fill.perfstudio.json')
        e.replace(sample)
        click((17,0))
        click((68,0),4)
        assert e.selected == {('object',0),('object',1)}
        send('<ButtonPress-1>',(-2,-2))
        send('<B1-Motion>',(88,30),state=256)
        send('<ButtonRelease-1>',(88,30))
        assert e.selected == {('object',0),('object',1),('object',2)}
        click((17,0))
        click((68,0),4)
        assert e.selected == {('object',0),('object',1)}
        expected = deepcopy(e.project)
        asked = []
        def choose_preview(title,labels,text,buttons):
            assert len(e.canvas.find_withtag('fill-preview')) == 2
            assert len(e.preview['fill_groups']) == 2
            asked.append(text)
            return 0
        with patch.object(e,'ask',return_value=['5','5','0','0','2','0','2','0']), patch.object(e,'choose',side_effect=choose_preview):
            e.fill()
            wait()
        saved = deepcopy(e.project)
        assert asked and 'Контур 1' in asked[0] and 'Контур 2' in asked[0]
        assert len(e.undo) == 1 and len(saved['fill_groups']) == 2 and saved['version'] == 4
        e.go_undo()
        assert e.project == expected
        e.go_redo()
        assert e.project == saved

        e.selected = {('object',0),('object',3)}
        with patch('workflow_ui.messagebox.showwarning') as warning:
            e.fill()
        assert e.selected == {('object',0),('object',3)} and 3 in e.fill_issues and warning.called
        assert e.project == saved
        e.selected = {('object',0),('object',2)}
        with patch.object(e,'ask',return_value=['1','1','0','0','0','0','2','0']), patch.object(e,'choose',return_value=0) as preview:
            e.fill()
            wait()
        assert e.project == saved and 'Совпадающие центры' in preview.call_args.args[2]

        with patch.object(e,'ask',return_value=['1','1','0','0','0','0','2','0']), patch.object(e,'choose',return_value=1):
            e.fill()
            wait()
        new = e.project['fill_groups'][-2:]
        a,b = (set(map(tuple,g['centers'])) for g in new)
        assert a & b
        e.go_undo()
        assert e.project == saved
        e.selected = {('object',0),('object',1)}
        with patch.object(e,'ask',return_value=['.1','.1','0','0','0','0','2','0']), patch('app.messagebox.showerror') as error:
            e.fill()
            wait()
        assert e.project == saved and '10 000' in error.call_args.args[1]

        output = output_dir.joinpath('selection-fill-ui.perfstudio.json')
        studio.save(output,saved)
        loaded = studio.load(output)
        assert loaded == saved
        e.replace(loaded,output)
        entry = e.sequence_entries()[0]
        assert entry[0] == ('object',4) and 'Путь' in entry[1]
        e.sequence.selection_set(0)
        e.sequence.event_generate('<<ListboxSelect>>')
        root.update()
        assert e.mode.get() == 'Узлы' and e.selected == {('object',4)}
        click((17,48))
        assert e.selected == {('node',4,1)}
        # The second ButtonPress is delivered to Tk's Double-Button binding.
        send('<ButtonPress-1>',(17,48),step=50)
        send('<B1-Motion>',(17,43),state=256,step=50)
        send('<ButtonRelease-1>',(17,43),step=50)
        assert math.dist(e.project['paths'][4]['curve']['nodes'][1],(17,43)) < .15
        assert e.project['paths'][4]['punch']['centers'] != loaded['paths'][4]['punch']['centers']
        assert e.project['paths'][3] == loaded['paths'][3]

        old = studio.fresh()
        curve = studio.polyline([(0,0),(24,0),(24,16),(0,16)],True)
        old['contour_groups'] = [contour_output.contour_group(curve,1,'uniform',0,False,10000)]
        legacy = output_dir / 'exe-legacy.perfstudio.json'
        studio.save(legacy,old)
        old = studio.load(legacy)
        e.replace(old)
        e.sequence.selection_set(0)
        e.sequence.event_generate('<<ListboxSelect>>')
        root.update()
        assert e.selected == {('legacy',0)} and 'без геометрии' in e.status.get()
        assert not e.canvas.find_withtag('edit-node')
        with patch.object(e,'ask',return_value=['4','0','1','0']), patch.object(e,'choose',return_value=None):
            e.convert_legacy()
        assert e.project == old
        with patch.object(e,'ask',return_value=['4','0','1','0']), patch.object(e,'choose',return_value=0):
            e.convert_legacy()
        assert not e.project['contour_groups'] and len(w.paths(e.project)) == 1
        e.go_undo()
        assert e.project == old
        e.go_redo()
        assert len(w.paths(e.project)) == 1
        assert not errors,errors
    finally:
        root.destroy()


if __name__ == '__main__':
    with TemporaryDirectory(prefix="selection-fill-") as directory:
        model(Path(directory))
        ui(Path(directory))
    print('PASS: selected fill, holes, overlaps, limits, roundtrip, drag and legacy conversion')
