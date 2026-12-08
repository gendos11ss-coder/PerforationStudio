# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Run a reproducible interactive-workflow check inside the packaged executable."""
import json
import math
from pathlib import Path
import time
import traceback

import contour_output
import studio
import workflow_geometry as workflow


def run(editor, directory):
    base = Path(directory).resolve(strict=True)
    result = base / 'exe-verification.json'
    if result.exists():
        raise ValueError('Укажите новую тестовую папку без exe-verification.json.')
    report = {}
    root = editor.root
    clock = 1000

    def send(event, point, state=0, step=600):
        nonlocal clock
        clock += step
        x,y = editor.screen(point)
        editor.canvas.event_generate(event,x=round(x),y=round(y),state=state,time=clock)
        root.update()

    def click(point, state=0):
        send('<ButtonPress-1>',point,state)
        send('<ButtonRelease-1>',point,state,30)

    def set_mode(mode):
        editor.mode.set(mode)
        editor.mode_changed()
        root.update()

    def select_row(row):
        editor.sequence.selection_clear(0,'end')
        editor.sequence.selection_set(row)
        editor.sequence.event_generate('<<ListboxSelect>>')
        root.update()

    def wait_worker():
        deadline = time.perf_counter()+10
        while editor.worker and time.perf_counter()<deadline:
            root.update()
            time.sleep(.005)
        assert not editor.worker

    def roundtrip(label):
        path = base / f'exe-{label}-saved.perfstudio.json'
        if path.exists():
            raise ValueError('Тестовый файл уже существует.')
        editor.filename = path
        assert editor.save()
        stored = studio.load(path)
        assert stored == editor.project
        editor.replace(stored,path)
        root.update()
        return stored

    # Only fixture parameters and preview responses are automated here. Actions
    # run through the packaged canvas/list bindings and project I/O methods.
    callbacks = root.report_callback_exception
    caught = []
    root.report_callback_exception = lambda *exc: caught.append(str(exc[1]))
    try:
        path = base/'exe-interactive.perfstudio.json'
        editor.replace(studio.load(path),path)
        root.update()
        set_mode('Объекты')
        click((17,0))
        click((68,0),4)
        assert editor.selected == {('object',0),('object',1)}
        seen = []

        def preview(title,labels,message,buttons):
            assert len(editor.canvas.find_withtag('fill-preview')) == 2
            seen.append(message)
            return 0

        editor.ask = lambda *a: ['5','5','0','0','2','0','2','0']
        editor.choose = preview
        editor.fill()
        wait_worker()
        assert seen and len(editor.project['fill_groups']) == 2 and len(editor.undo) == 1
        editor.go_undo()
        assert 'fill_groups' not in editor.project
        editor.go_redo()
        original = roundtrip('filled')
        report['fill_counts'] = [len(g['centers']) for g in original['fill_groups']]
        for i in range(len(original['fill_groups'])):
            with (base/f'exe-group-{i+1}.dst').open('xb') as data:
                data.write(studio.export_data(original,f'GROUP-{i+1}',fill_group=i))
        with (base/'exe-source.dxf').open('xb') as data:
            data.write(contour_output.dxf_data(original['paths'][0]['curve']))

        select_row(0)
        assert editor.mode.get() == 'Узлы' and editor.selected == {('object',4)}
        click((17,48))
        assert editor.selected == {('node',4,1)}
        send('<ButtonPress-1>',(17,48),step=50)
        send('<B1-Motion>',(17,43),state=256,step=50)
        send('<ButtonRelease-1>',(17,43),step=50)
        assert math.dist(editor.project['paths'][4]['curve']['nodes'][1],(17,43)) < .2
        assert editor.project['paths'][4]['punch']['centers'] != original['paths'][4]['punch']['centers']
        assert editor.project['paths'][3] == original['paths'][3]
        edited = roundtrip('edited')
        report['moved_node'] = edited['paths'][4]['curve']['nodes'][1]
        report['punch_centers_changed'] = True

        path = base/'exe-legacy.perfstudio.json'
        old = studio.load(path)
        editor.replace(old,path)
        root.update()
        select_row(0)
        assert editor.selected == {('legacy',0)} and 'без геометрии' in editor.status.get()
        assert not editor.canvas.find_withtag('edit-node')
        editor.ask = lambda *a: ['4','0','1','0']
        editor.choose = lambda *a: None
        editor.convert_legacy()
        assert editor.project == old
        editor.choose = lambda *a: 0
        editor.convert_legacy()
        assert not editor.project['contour_groups'] and len(workflow.paths(editor.project)) == 1
        editor.go_undo()
        assert editor.project == old
        editor.go_redo()
        converted = roundtrip('converted')
        select_row(0)
        assert editor.mode.get() == 'Узлы' and editor.canvas.find_withtag('edit-node')
        report['converted_centers'] = len(workflow.paths(converted)[0][1]['punch']['centers'])
        assert not caught, caught
        report['status'] = 'pass'
    except Exception:
        report.update(status='failed',traceback=traceback.format_exc(),callbacks=caught)
    finally:
        root.report_callback_exception = callbacks
    with result.open('x',encoding='utf-8') as stream:
        json.dump(report,stream,ensure_ascii=False,indent=2)
    return 0 if report['status'] == 'pass' else 1
