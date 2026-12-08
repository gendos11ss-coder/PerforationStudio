# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Regression check for routing selected fill groups through the Tk commands."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import tkinter as tk
from unittest.mock import patch

from format_checks import check_dst, rejects

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import app
import contour_output
from punch_optimize import SearchResult
import studio


def rectangle(x, width, height):
    return studio.obj(studio.polyline([(x,0),(x+width,0),(x+width,height),(x,height)], True))


def main(folder):
    root = tk.Tk()
    errors = []
    root.report_callback_exception = lambda *exc: errors.append(exc)
    editor = app.Studio(root)

    def wait():
        deadline = monotonic() + 15
        while editor.worker and monotonic() < deadline:
            root.update()
            sleep(.005)
        assert not editor.worker and not errors, errors

    def fill(indices):
        editor.selected = {('object', i) for i in indices}
        with patch.object(editor, 'ask', return_value=['2','2','0','0','2','0','2','0']), \
                patch.object(editor, 'choose', return_value=0):
            editor.fill()
            wait()

    def optimize(selection=()):
        editor.selected = set(selection)
        with patch.object(editor, 'ask', return_value=['2','1']):
            editor.search()
            wait()

    def check_export(project, index):
        group = project['fill_groups'][index]
        saved = studio.current_route(project, fill_group=index)
        assert Counter(saved) == Counter(map(tuple, group['centers']))
        with patch('studio.nearest_points', side_effect=AssertionError('Saved route was ignored')):
            data = studio.export_data(project, 'FILL', fill_group=index)
        check_dst(data, saved, project['origin'])

    try:
        sample = studio.load(ROOT/'examples'/'selection-fill.perfstudio.json')
        project = studio.fresh()
        project['paths'] = [rectangle(0,228,20), rectangle(250,18,14), deepcopy(sample['paths'][4])]
        project['version'] = 3
        project['manual_paths'] = True
        project['contour_groups'] = [contour_output.contour_group(
            rectangle(300,24,16)['curve'], 4, 'uniform', 0, False, studio.LIMIT)]
        editor.replace(project)
        fill([0])
        single = deepcopy(editor.project)
        assert not single['centers'] and len(single['fill_groups'][0]['centers']) == 1017
        assert 'route' not in single['fill_groups'][0]
        previous_undo = len(editor.undo)
        optimize()
        assert len(editor.undo) == previous_undo + 1
        check_export(editor.project, 0)
        editor.go_undo()
        assert editor.project == single
        editor.go_redo()
        check_export(editor.project, 0)

        fill([1])
        first_record = deepcopy(editor.project['fill_groups'][0]['route'])
        optimize([('filled',1), ('object',2), ('legacy',0)])
        assert editor.project['fill_groups'][0]['route'] == first_record
        check_export(editor.project, 1)

        before = deepcopy(editor.project)
        editor.sequence.selection_clear(0, 'end')
        for row, (key, _) in enumerate(editor.sequence_entries()):
            if key[0] == 'filled':
                editor.sequence.selection_set(row)
        editor.sequence.event_generate('<<ListboxSelect>>')
        root.update()
        assert editor.selected == {('filled',0), ('filled',1)} and not errors
        started = Event()
        real_optimize = app.optimize

        def stop_in_second(points, *settings, cancel, **kwargs):
            if len(points) == 1017:
                return real_optimize(points, *settings, cancel=cancel, **kwargs)
            started.set()
            deadline = monotonic() + 10
            while not cancel() and monotonic() < deadline:
                sleep(.005)
            assert cancel()
            return SearchResult([], (), (), 0, 0, True, True, 0)

        previous_undo = len(editor.undo)
        with patch.object(editor, 'ask', return_value=['2','1']), \
                patch('app.optimize', side_effect=stop_in_second):
            editor.search()
            assert started.wait(10)
            editor.stop()
            wait()
        assert editor.project == before and len(editor.undo) == previous_undo
        with patch.object(editor, 'ask', return_value=None):
            editor.search()
        assert editor.project == before and not editor.worker

        optimize([('filled',0), ('filled',1), ('object',2)])
        assert len(editor.undo) == previous_undo + 1
        path = folder / 'routes.perfstudio.json'
        studio.save(path, editor.project)
        reloaded = studio.load(path)
        assert reloaded == editor.project
        editor.replace(reloaded, path)
        for index in (0, 1):
            check_export(reloaded, index)
        saved_dst = folder / 'chosen-fill.dst'
        with patch.object(editor, 'choose', side_effect=lambda title, labels, *_: next(
                i for i, label in enumerate(labels) if label.startswith('Заполнение 2 ·'))), \
                patch('app.filedialog.asksaveasfilename', return_value=str(saved_dst)):
            editor.export()
            wait()
        check_dst(saved_dst.read_bytes(), studio.current_route(reloaded, fill_group=1), reloaded['origin'])
        assert reloaded['paths'][2] == project['paths'][2]
        assert reloaded['contour_groups'] == project['contour_groups']
        check_dst(studio.export_data(reloaded, 'MANUAL', manual=True),
                  project['paths'][2]['punch']['centers'], project['origin'])
        check_dst(studio.export_data(reloaded, 'LEGACY', group=0),
                  project['contour_groups'][0]['centers'], project['origin'])
        moved = deepcopy(reloaded)
        studio.transform(moved, 2, 3)
        assert all('route' not in group for group in moved['fill_groups'])
        invalid = deepcopy(reloaded)
        invalid['fill_groups'][0]['route']['route'].pop()
        rejects(lambda: studio.save(path, invalid))

        area = studio.fresh()
        area['paths'] = [dict(rectangle(0,18,14), role='outer')]
        editor.replace(area)
        with patch.object(editor, 'ask', return_value=['2','2','0','0','2','0','2']):
            editor.fill_work_area()
            wait()
        assert editor.project['centers'] and 'fill_groups' not in editor.project
        optimize()
        check_dst(studio.export_data(editor.project, 'ORDINARY'),
                  studio.current_route(editor.project), editor.project['origin'])
    finally:
        root.destroy()


if __name__ == '__main__':
    with TemporaryDirectory(prefix='selection-fill-routes-') as directory:
        main(Path(directory))
    print('PASS: 1017 centers, selected and multiple groups, mixed paths, cancellation, roundtrip and DST')
