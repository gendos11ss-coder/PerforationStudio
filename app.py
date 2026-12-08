# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Perforation Studio desktop editor."""
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict
import math
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
from threading import Event, Thread
from uuid import uuid4
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from shapely.errors import ShapelyError

import click_trace
import contour_output
from center_canvas import CenterCanvas, CenterIndex, PathCenterIndex, marker_radius
import curve_path as curves
import frozen_tk
from punch_optimize import MAX_OPTIMIZED, SearchResult, optimize, score
from punch_program import DstCollision, is_travel
import standard_dxf
import studio
import scan_background
import workflow_geometry as workflow
from workflow_ui import WorkflowCommands

PROJECT = [('Проект перфорации', '*.perfstudio.json')]
OBJECT_PICK_PX = 12
CENTER_PICK_PAD_PX = 4


class Studio(WorkflowCommands):
    def __init__(self, root):
        self.root = root
        self.project = studio.fresh()
        self.saved = deepcopy(self.project)
        self.filename = None
        self.undo, self.redo = [], []
        self.selected = set()
        self.trace = curves.empty_curve()
        self.saved_trace = deepcopy(self.trace)
        self.gesture = None
        self.worker = None
        self.pivot = None
        self.preview = None
        self.offset_preview = None
        self.scale = 3.
        self.x0, self.y0 = 120., 430.
        self.mode = tk.StringVar(value='Объекты')
        self.status = tk.StringVar()
        self.details = tk.StringVar()
        self.show_route = tk.BooleanVar(value=True)
        self.only_travel = tk.BooleanVar()
        self.show_region = tk.BooleanVar(value=True)
        self.scan_source = self.scan_image = self.scan_photo = self.scan_view = None
        self.menu()
        bar = ttk.Frame(root, padding=5)
        bar.pack(fill='x')
        for label, command in [('Импорт…', self.import_file), ('Вписать', self.fit),
                               ('Скан…', self.open_scan), ('Заполнить…', self.fill),
                               ('Оптимизировать…', self.search), ('Стоп', self.stop)]:
            ttk.Button(bar, text=label, command=self.safe(command)).pack(side='left', padx=2)
        workspace = ttk.Frame(root)
        workspace.pack(fill='both', expand=True)
        self.workflow_panel(workspace)
        self.setup_sequence(workspace)
        self.canvas = tk.Canvas(workspace, bg='white', highlightthickness=1,
                                highlightbackground='#bcbcbc', takefocus=True)
        self.canvas.pack(side='left', fill='both', expand=True, padx=4)
        self.center_canvas = CenterCanvas(self.canvas)
        self.center_index = CenterIndex()
        self.path_center_index = PathCenterIndex()
        self.legacy_center_index = PathCenterIndex()
        self.fill_outline = []
        self.fill_issues = {}
        self.redraw_job = None
        ttk.Label(root, textvariable=self.details, padding=(8, 3)).pack(fill='x')
        ttk.Label(root, textvariable=self.status, padding=(8, 3)).pack(fill='x')
        for event, callback in {
            '<Button-1>': self.press, '<B1-Motion>': self.motion, '<ButtonRelease-1>': self.release,
            '<Motion>': self.trace_motion, '<Double-Button-1>': self.double, '<Button-3>': self.right,
            '<Button-2>': self.pan_start, '<B2-Motion>': self.pan, '<ButtonRelease-2>': self.pan_release,
            '<MouseWheel>': self.zoom, '<Configure>': self.request_draw,
            '<Delete>': self.delete, '<BackSpace>': self.backspace, '<Return>': self.finish_trace,
            '<Shift-Return>': self.finish_open, '<space>': self.toggle, '<Escape>': self.escape, '<Control-KeyPress>': self.history_key,
        }.items():
            self.canvas.bind(event, self.safe(callback))
        root.protocol('WM_DELETE_WINDOW', self.safe(self.close))
        root.geometry('1110x730')
        self.mode_changed()

    def safe(self, command):
        def invoke(*args):
            try:
                return command(*args)
            except DstCollision as exc:
                self.status.set('DST не записан: есть совпадения координат.')
                window = tk.Toplevel(self.root)
                window.title('Совпадения координат DST')
                window.transient(self.root)
                body = tk.Text(window, width=76, height=16, wrap='word')
                scroll = ttk.Scrollbar(window, command=body.yview)
                body.configure(yscrollcommand=scroll.set)
                body.pack(side='left', fill='both', expand=True)
                scroll.pack(side='right', fill='y')
                body.insert('1.0', str(exc))
                body.configure(state='disabled')
                window.bind('<Escape>', lambda e: window.destroy())
                return 'break'
            except (ValueError, OSError, KeyError, TypeError, IndexError, OverflowError, ShapelyError) as exc:
                self.preview = None
                self.gesture = None
                self.status.set(str(exc))
                self.draw()
                messagebox.showerror('Perforation Studio', str(exc), parent=self.root)
                return 'break'
        return invoke

    def menu(self):
        main = tk.Menu(self.root)
        self.root.config(menu=main)
        groups = [
            ('Файл', [('Новый', self.new), ('Открыть…', self.open), ('Сохранить', self.save),
                      ('Сохранить как…', lambda: self.save(True)), ('Импорт…', self.import_file),
                      ('Открыть файл скана…', self.open_scan), ('Со сканера…', self.from_scanner),
                      ('Экспорт DST…', self.export), ('Экспорт контура в DXF…', self.export_dxf)]),
            ('Правка', [('Отменить  Ctrl+Z', self.go_undo), ('Вернуть  Ctrl+Y', self.go_redo),
                         ('Удалить  Delete', self.delete), ('Закончить открытую линию', self.finish_open), ('Замкнуть обводку', self.finish_trace),
                         ('Разорвать по узлу', self.split), ('Сменить направление пути', self.reverse_path),
                         ('Соединить концы', self.join), ('Прямая', lambda: self.convert('line')),
                         ('Дуга…', lambda: self.convert('arc')), ('Кубическая Безье', lambda: self.convert('cubic'))]),
            ('Деталь', [('Назначить внешним контуром', lambda: self.role('outer')),
                        ('Назначить вырезами', lambda: self.role('hole')),
                        ('Снять назначение', lambda: self.role('unassigned')),
                        ('Проверить область', self.check_area), ('Отступ…', self.independent_offset),
                        ('Отступ рабочей области…', self.offset),
                        ('Убрать отступ', self.clear_offset), ('Точный перенос…', self.move_exact),
                        ('Точный поворот…', self.rotate_exact)]),
            ('Перфорация', [('Заполнить…', self.fill), ('Заполнить с исключениями…', self.fill_with_exclusions),
                           ('Заполнить рабочую область…', self.fill_work_area),
                           ('Создать путь по порядку центров…', self.convert_legacy), ('Создать путь проколов…', self.make_punch),
                           ('Шаг и начало пути…', self.edit_punch), ('Начать путь с выбранного узла', self.start_here),
                           ('Последовательность путей', self.toggle_sequence), ('Проколы по внешнему контуру…', self.contour_punches),
                           ('Удалить группу проколов…', self.remove_contour_group), ('Проверить центры', self.verify),
                           ('Простой маршрут (до 10 000)', self.simple_search),
                           ('Визуальный диаметр…', self.diameter), ('Оптимизировать… (до 10 000)', self.search),
                           ('Остановить', self.stop), ('Обратить маршрут', self.reverse),
                           ('Координаты нуля…', lambda: self.origin_exact(False)),
                           ('Ноль от первого прокола…', lambda: self.origin_exact(True))]),
        ]
        self.context = tk.Menu(self.root, tearoff=False)
        for group, entries in groups:
            menu = tk.Menu(main, tearoff=False)
            main.add_cascade(label=group, menu=menu)
            for name, command in entries:
                menu.add_command(label=name, command=self.safe(command))
        view = tk.Menu(main, tearoff=False)
        main.add_cascade(label='Вид', menu=view)
        for title, command in [('Вписать', self.fit), ('Показать / скрыть подложку', self.toggle_scan),
                               ('Положение и прозрачность подложки…', self.scan_settings),
                               ('Убрать подложку', self.remove_scan)]:
            view.add_command(label=title, command=self.safe(command))
        for title, command in [('Отступ…', self.independent_offset), ('Создать путь проколов…', self.make_punch),
                               ('Шаг и начало пути…', self.edit_punch), ('Сменить направление', self.reverse_path),
                               ('Начать с выбранного узла', self.start_here), ('Разорвать по узлу', self.split),
                               ('Соединить концы', self.join), ('Прямая', lambda: self.convert('line')),
                               ('Кубическая Безье', lambda: self.convert('cubic')), ('Удалить', self.delete)]:
            self.context.add_command(label=title, command=self.safe(command))
        for title, var in [('Маршрут', self.show_route), ('Только переезды', self.only_travel),
                           ('Граница отступа', self.show_region)]:
            view.add_checkbutton(label=title, variable=var, command=self.draw)

    def ready(self):
        if self.worker:
            raise ValueError('Дождитесь окончания операции или нажмите «Стоп».')

    def snapshot(self):
        self.ready()
        return deepcopy(self.project)

    def commit(self, candidate, keep=False):
        old_paths = {item['punch']['id']: item for _, item in workflow.paths(self.project)}
        for _, item in workflow.paths(candidate):
            options = item['punch']
            old = old_paths.get(options['id'])
            if old is not None and options['start'] == old['punch']['start']:
                workflow.start_after_edit(old, item)
        workflow.update(candidate, self.project, studio.LIMIT)
        if 'fill_groups' in candidate:
            candidate['version'] = 4
        elif workflow.paths(candidate) or any(k in candidate for k in ('scan', 'manual_paths')):
            candidate['version'] = max(3,candidate['version'])
        previous_count = studio.total_centers(self.project)
        if candidate != self.project:
            self.undo.append(self.project)
            self.project = candidate
            self.redo.clear()
            if not keep:
                self.selected.clear()
        self.preview = None
        self.draw()
        new_count = studio.total_centers(self.project)
        if previous_count != new_count:
            self.status.set(f'Центров в проекте: {previous_count} → {new_count} из {studio.LIMIT}.')

    def diagnose_edited(self, indices):
        changed = False
        for i in indices:
            item = self.project['paths'][i]
            issue = None
            try:
                curves.checked_points(item['curve'])
            except ValueError as exc:
                issue = str(exc)
                self.status.set(f'Объект {i+1}: {issue} Правку можно продолжить или отменить.')
            if issue != item.get('issue'):
                item['issue'] = issue
                changed = True
        if changed:
            self.draw()

    def go_undo(self, event=None):
        self.ready()
        if self.undo:
            self.redo.append(self.project)
            self.project = self.undo.pop()
            self.selected.clear()
            self.escape()
            self.describe_selection()
        return 'break'

    def go_redo(self, event=None):
        self.ready()
        if self.redo:
            self.undo.append(self.project)
            self.project = self.redo.pop()
            self.selected.clear()
            self.escape()
            self.describe_selection()
        return 'break'

    def history_key(self, event):
        # Windows virtual key codes keep these shortcuts usable in Cyrillic layouts.
        if event.keysym.lower() == 'z' or sys.platform == 'win32' and event.keycode == 90:
            return self.go_undo()
        if event.keysym.lower() == 'y' or sys.platform == 'win32' and event.keycode == 89:
            return self.go_redo()

    def allow_close(self):
        self.ready()
        if self.project == self.saved and self.trace == self.saved_trace:
            return True
        answer = messagebox.askyesnocancel('Проект изменён', 'Сохранить изменения проекта?', parent=self.root)
        return answer is False or (answer is True and self.save())

    def close(self):
        if self.allow_close():
            self.root.destroy()

    def replace(self, project, path=None):
        self.trace = curves.empty_curve()
        if 'draft' in project:
            project = dict(project)
            self.trace = project.pop('draft')
        self.saved_trace = deepcopy(self.trace)
        self.project, self.filename = project, path
        self.saved = deepcopy(project)
        self.undo.clear()
        self.redo.clear()
        self.selected.clear()
        self.gesture = self.preview = None
        self.fill_issues.clear()
        if self.trace['nodes']:
            self.mode.set('Обводка')
        self.fit()
        if (workflow.paths(self.project) or self.project.get('contour_groups') or self.project.get('fill_groups')) and not self.sequence_frame.winfo_manager():
            self.toggle_sequence()

    def new(self):
        if self.allow_close():
            self.replace(studio.fresh())

    def open(self):
        if not self.allow_close():
            return
        path = filedialog.askopenfilename(parent=self.root, filetypes=PROJECT)
        if path:
            self.replace(studio.load(path), path)

    def save(self, as_new=False):
        self.ready()
        path = self.filename
        if not path or as_new:
            path = filedialog.asksaveasfilename(parent=self.root, filetypes=PROJECT, defaultextension='.perfstudio.json')
        if not path:
            return False
        data = dict(self.project, draft=self.trace) if self.trace['nodes'] else self.project
        studio.save(path, data)
        self.filename, self.saved = path, deepcopy(self.project)
        self.saved_trace = deepcopy(self.trace)
        self.draw()
        return True

    def ask(self, title, fields):
        window = tk.Toplevel(self.root)
        window.title(title)
        window.transient(self.root)
        entries, result = [], []
        for i, (label, initial) in enumerate(fields):
            ttk.Label(window, text=label).grid(row=i, column=0, sticky='w', padx=9, pady=4)
            entry = ttk.Entry(window, width=28)
            entry.insert(0, str(initial))
            entry.grid(row=i, column=1, padx=9, pady=4, sticky='ew')
            entries.append(entry)

        def accept(event=None):
            result.extend(e.get() for e in entries)
            window.destroy()

        ttk.Button(window, text='Отмена', command=window.destroy).grid(row=len(fields), column=0, pady=8)
        ttk.Button(window, text='Применить', command=accept).grid(row=len(fields), column=1, pady=8)
        window.bind('<Return>', accept)
        window.bind('<Escape>', lambda e: window.destroy())
        entries[0].focus_set()
        entries[0].selection_range(0, 'end')
        window.grab_set()
        self.root.wait_window(window)
        return result or None

    def choose(self, title, labels, message='', buttons=('Выбрать', 'Отмена')):
        window = tk.Toplevel(self.root)
        window.title(title)
        window.transient(self.root)
        result = []
        if message.count('\n') > 12 or len(message) > 1400:
            body = ttk.Frame(window)
            body.pack(fill='both',expand=True,padx=12,pady=8)
            text = tk.Text(body,width=68,height=14,wrap='word')
            bar = ttk.Scrollbar(body,command=text.yview)
            bar.pack(side='right',fill='y')
            text.pack(side='left',fill='both',expand=True)
            text.configure(yscrollcommand=bar.set)
            text.insert('1.0',message)
            text.configure(state='disabled')
        elif message:
            ttk.Label(window, text=message, justify='left', wraplength=560).pack(padx=12, pady=8)
        if labels:
            selector = ttk.Combobox(window, values=labels, state='readonly', width=66)
            selector.current(0)
            selector.pack(padx=12, pady=8)

        def finish(value):
            result.append(selector.current() if labels and value == 0 else value)
            window.destroy()

        bar = ttk.Frame(window, padding=8)
        bar.pack()
        for i, label in enumerate(buttons):
            ttk.Button(bar, text=label, command=lambda i=i: finish(i if i < len(buttons)-1 else None)).pack(
                side='left', padx=4)
        window.bind('<Return>', lambda e: finish(0))
        window.bind('<Escape>', lambda e: window.destroy())
        window.grab_set()
        window.focus_set()
        self.root.wait_window(window)
        return result[0] if result else None

    def import_file(self):
        self.ready()
        path = filedialog.askopenfilename(parent=self.root, filetypes=[('Чертежи DXF / HPGL', '*.dxf *.plt *.cut')])
        if not path:
            return
        if Path(path).suffix.lower() == '.dxf':
            self.run('Чтение DXF', lambda stop, report: standard_dxf.read_drawing(path, stop),
                     lambda drawing: self.import_dxf(path, drawing))
        else:
            values = self.ask('Масштаб HPGL', [('Миллиметров на единицу HPGL', .025)])
            if values:
                self.import_preview(path, float(values[0]))

    def import_dxf(self, path, drawing):
        units = drawing.units
        if units not in standard_dxf.UNITS:
            values = self.ask('DXF без однозначных единиц', [('Код: 4 мм, 5 см, 6 м, 1 дюймы', 4)])
            if not values:
                return
            units = int(values[0])
            if units not in standard_dxf.UNITS:
                raise ValueError('Неизвестный код единиц DXF.')
        self.import_preview(path, units)

    def import_preview(self, path, units):
        def apply(result):
            objects, report = result
            box = report['bounds']
            dimensions = (f'{box[2]-box[0]:.3f} × {box[3]-box[1]:.3f} мм\n'
                          f'X {box[0]:.3f}…{box[2]:.3f}, Y {box[1]:.3f}…{box[3]:.3f}') if box else 'Нет геометрии'
            summary = '\n'.join(f'{label}: ' + (', '.join(f'{key} × {count}' for key, count in report.get(field, {}).items()) or '—')
                                for label, field in [('Импортировано','imported'), ('Команды','commands'),
                                                     ('Пропущено','skipped'), ('Аппроксимации','approximated')])
            closed = sum(o['curve']['closed'] for o in objects)
            units_label = standard_dxf.UNITS[units][0] if Path(path).suffix.lower() == '.dxf' else 'единицы HPGL'
            prompt = (f'{Path(path).name}\nЕдиницы: {units_label}. Масштаб: {report["scale"]:g} мм/ед.\n{dimensions}\n'
                      f'Объекты: {len(objects)}, замкнутых {closed}, открытых {len(objects)-closed}.\n'
                      f'Геометрических дефектов DXF: {report.get("drafts",0)}.\n'
                      f'{summary}\n\nДобавить исходную геометрию? Назначения выберите на холсте.')
            if objects and messagebox.askokcancel('Предпросмотр импорта', prompt, parent=self.root):
                candidate = self.snapshot()
                candidate['paths'].extend(objects)
                candidate['imports'].append(dict(file=Path(path).name, **report))
                self.commit(candidate)
                self.fit()
            elif not objects:
                messagebox.showinfo('Предпросмотр импорта', prompt, parent=self.root)

        self.run('Импорт', lambda stop, report: studio.imported(path, units, stop), apply)

    def run(self, label, work, apply):
        self.ready()
        queue, cancel = SimpleQueue(), Event()
        self.worker = cancel
        self.status.set(label + '…')

        def compute():
            try:
                result = work(cancel.is_set, lambda *data: queue.put(('progress', data)))
                queue.put(('done', result))
            except Exception as exc:
                queue.put(('error', exc))

        def poll():
            latest = None
            while True:
                try:
                    tag, value = queue.get_nowait()
                except Empty:
                    if latest is not None and not cancel.is_set():
                        self.status.set(label + ' · ' + ' / '.join(str(x) for x in latest))
                    self.root.after(50, self.safe(poll))
                    return
                if tag == 'progress':
                    latest = value
                    continue
                self.worker = None
                if cancel.is_set():
                    self.status.set('Операция остановлена.')
                elif tag == 'error':
                    if cancel.is_set():
                        self.status.set('Операция остановлена.')
                    else:
                        raise value
                else:
                    self.status.set(label + ' · готово')
                    apply(value)
                return

        Thread(target=compute, daemon=True).start()
        self.root.after(50, self.safe(poll))

    def stop(self):
        if self.worker:
            self.worker.set()
            self.status.set('Остановка…')

    def world(self, x, y):
        return (x-self.x0)/self.scale, (self.y0-y)/self.scale

    def screen(self, point):
        return self.x0+point[0]*self.scale, self.y0-point[1]*self.scale

    def line(self, points, **style):
        coords = [v for p in points for v in self.screen(p)]
        if len(coords) >= 4:
            style.setdefault('tags','detail')
            self.canvas.create_line(*coords, **style)

    def marker(self, point, radius, color, square=False, *, tags=()):
        x,y = self.screen(point)
        draw = self.canvas.create_rectangle if square else self.canvas.create_oval
        draw(x-radius,y-radius,x+radius,y+radius, fill='white', outline=color, width=1,tags=(('detail',tags) if tags else 'detail'))

    def request_draw(self, event=None):
        if self.redraw_job is None:
            self.redraw_job = self.root.after(16,self.draw_pending)

    def draw_pending(self):
        self.redraw_job = None
        self.safe(self.draw)()

    def flush_draw(self):
        if self.redraw_job is not None:
            self.draw()

    def draw(self):
        if self.redraw_job is not None:
            self.root.after_cancel(self.redraw_job)
            self.redraw_job = None
        canvas = self.canvas
        canvas.delete('!center-raster')
        p = self.preview or self.project
        self.draw_scan(p)
        self.draw_fill_outline()
        selected_objects = self.object_indices()
        for i, item in enumerate(p['paths']):
            c = item['curve']
            color = ('#c00020' if i in selected_objects else '#007681' if 'punch' in item else
                     '#277e59' if item.get('derived_offset') else '#171717')
            width = 3 if i in selected_objects else 2 if item['role'] != 'unassigned' or 'punch' in item else 1
            if i in self.fill_issues:
                self.line(self.display_points(c),fill='#e48d00',width=6)
            self.line(self.display_points(c), fill=color, width=width,
                      tags=('edit-curve',) if i in selected_objects else ())
            if len(c['nodes']) == 1 and (self.mode.get() != 'Узлы' or i not in selected_objects):
                self.marker(c['nodes'][0], 3, color, square=True)
            if item.get('issue') and c['nodes']:
                x,y = self.screen(c['nodes'][0])
                canvas.create_text(x,y-8,text='!',fill='#984b00',font=('Segoe UI',10,'bold'),tags='detail')
            if self.mode.get() == 'Участки' or self.mode.get() == 'Узлы' and i in selected_objects:
                for j, q in enumerate(c['nodes']):
                    self.marker(q, 3, '#c00020' if ('node', i, j) in self.selected else color,
                                j not in click_trace.round_nodes(c),tags='edit-node')
                for j, section in enumerate(c['segments']):
                    if ('segment', i, j) in self.selected:
                        self.line((q for _,q in curves.sample_segment(c,j)), fill='#c00020', width=3)
                        if section['type'] == 'cubic':
                            a,b = curves.ends(c,j)
                            for end,key in [(a,'c1'),(b,'c2')]:
                                self.line([end,section[key]], fill='#a03a49', dash=(3,3))
                                self.marker(section[key],4,'#c00020')
        if self.offset_preview is not None and p['offset']:
            source = studio.shape(p['offset']['source'])
            current = studio.shape(p['offset']['area'])
            outer, holes = self.offset_preview
            for i, (before, after) in enumerate(zip(
                    (source.exterior, *source.interiors), (current.exterior, *current.interiors))):
                touched = outer if i == 0 else i-1 in holes
                if touched:
                    self.line(before.coords, fill='#6d7685', dash=(5,3), width=2)
                    self.line(after.coords, fill='#007c72' if i == 0 else '#2758a5', width=3)
                else:
                    self.line(after.coords, fill='#92979e', width=2)
        elif self.show_region.get() and p['offset']:
            for key,col in [('source','#75808a'),('area','#007c72')]:
                polygon = studio.shape(p['offset'][key])
                for ring in [polygon.exterior, *polygon.interiors]:
                    self.line(ring.coords, fill=col, dash=(5,3), width=2)
        moving_centers = self.gesture and 'center_delta' in self.gesture
        record = p['route'] if not moving_centers else None
        if self.show_route.get():
            routes = [record, *(group.get('route') for group in p.get('fill_groups', []))]
            for entry in routes:
                if entry:
                    self.draw_free_route(entry['route'], p['origin'])
            for group in p.get('contour_groups', []):
                points = group['centers']
                for start in range(0, len(points), 1023):
                    self.line(points[start:start+1024], fill='#739db1', tags='route')
        self.canvas.tag_raise('edit-curve')
        self.draw_centers(p)
        self.canvas.tag_raise('edit-node')
        if self.show_route.get():
            self.draw_workflow_routes(p)
        if self.sequence_frame.winfo_manager():
            self.sync_sequence()
        if record and self.show_route.get():
            for q,title,color in [(record['route'][0],'1','#007252'),(record['route'][-1],'Конец','#7b3285')]:
                x,y = self.screen(q)
                canvas.create_text(x+8,y-10,text=title,anchor='w',fill=color,font=('Segoe UI',9,'bold'),tags='route')
        self.cross(p['origin'], 'Ноль', '#006196')
        if self.pivot:
            self.cross(self.pivot, 'Центр вращения', '#986224')
        if self.trace['nodes']:
            self.line(self.display_points(self.trace), fill='#c00020',width=2)
            for i,q in enumerate(self.trace['nodes']):
                self.marker(q,4,'#c00020',i not in click_trace.round_nodes(self.trace))
        g = self.gesture
        if g and g.get('box'):
            canvas.create_rectangle(*g['pixel'], *g['box'], outline='#c00020', dash=(4,3), tags='selection-box')
        flags = []
        if p['centers']:
            flags.append('центры проверены' if p['verified'] else 'требуется проверка центров')
            if not record:
                flags.append('маршрут требуется')
        if record:
            before, after = record['baseline'], record['best']
            legs = math.dist(p['origin'],record['route'][0]), math.dist(record['route'][-1],p['origin'])
            method = 'простой маршрут' if record.get('method') == 'simple' else f'вариантов {record["variants"]}'
            flags.append(f'{method} · длинных {before[0]} → {after[0]} · '
                         f'переезды {before[1]:.1f} → {after[1]:.1f} мм · путь {before[2]:.1f} → {after[2]:.1f} мм · '
                         f'от / до нуля {legs[0]:.1f} / {legs[1]:.1f} мм')
        if p.get('contour_groups'):
            flags.append(f'«По контуру»: групп {len(p["contour_groups"])}')
        self.details.set(f'Объекты {len(p["paths"])} · центры {studio.total_centers(p)} / {studio.LIMIT} · ' +
                         ' · '.join(flags))
        self.root.title('Perforation Studio — ' + (Path(self.filename).name if self.filename else 'Новый проект')
                        + (' *' if self.project != self.saved or self.trace != self.saved_trace else ''))

    def cross(self, q, title, color):
        x,y = self.screen(q)
        self.canvas.create_line(x-8,y,x+8,y,fill=color,width=2)
        self.canvas.create_line(x,y-8,x,y+8,fill=color,width=2)
        self.canvas.create_text(x+10,y+8,text=title,anchor='nw',fill=color)

    def draw_centers(self, project):
        moved = self.gesture.get('center_delta') if self.gesture else None
        shift = (moved[0]*self.scale,-moved[1]*self.scale) if moved is not None else None
        indices = (i for kind,i,*_ in self.selected if kind == 'center')
        groups = tuple((kind,tuple(sorted(self.selected_groups(kind)))) for kind in ('legacy','filled'))
        self.center_canvas.draw(project,indices,(self.scale,self.x0,self.y0),shift,
                                picked=self.object_indices(),picked_groups=groups)

    def fit(self):
        self.canvas.update_idletasks()
        points = [p for o in self.project['paths'] for p in self.display_points(o['curve'])]
        points += self.project['centers']
        if scan := self.project.get('scan'):
            if scan['visible']:
                x1,y1,x2,y2 = scan_background.extent(scan)
                points.extend(((x1,y1),(x2,y2)))
        points.extend(self.trace['nodes'])
        for group in (*self.project.get('contour_groups', []),*self.project.get('fill_groups', [])):
            points.extend(group['centers'])
        if not points:
            self.draw()
            return
        xs,ys = zip(*points)
        w,h = self.canvas.winfo_width(),self.canvas.winfo_height()
        self.scale = max(.0001, min(600, (w-65)/max(1,max(xs)-min(xs)), (h-65)/max(1,max(ys)-min(ys))))
        self.x0 = w/2-self.scale*(min(xs)+max(xs))/2
        self.y0 = h/2+self.scale*(min(ys)+max(ys))/2
        self.draw()

    def pan_start(self, e):
        self.pan_point = e.x,e.y
        self.pan_delta = (0,0)

    def pan(self, e):
        x,y = self.pan_point
        dx,dy = e.x-x,e.y-y
        self.x0 += dx
        self.y0 += dy
        self.pan_point = e.x,e.y
        self.canvas.move('all',dx,dy)
        self.pan_delta = self.pan_delta[0]+dx,self.pan_delta[1]+dy
        if max(map(abs,self.pan_delta)) > 80:
            self.pan_delta = (0,0)
            self.request_draw()

    def pan_release(self, e):
        self.request_draw()

    def zoom(self, e):
        x,y = self.world(e.x,e.y)
        self.scale = max(.0001,min(600,self.scale*1.16**(e.delta/120)))
        self.x0,self.y0 = e.x-x*self.scale,e.y+y*self.scale
        self.request_draw()

    def mode_changed(self, event=None):
        hints = {
            'Объекты': 'Щелчок по линии или проколу пути выбирает объект. Shift — следующий объект рядом.',
            'Узлы': 'Тяните узлы. Двойной щелчок по линии вставляет узел, Ctrl выбирает несколько.',
            'Участки': 'Тяните линию Безье или её ручки. ПКМ открывает преобразование и удаление.',
            'Обводка': 'ЛКМ — угол, ПКМ — кривая, Enter — замкнуть, Shift+Enter — открытая линия, Backspace — назад, Esc — отмена.',
            'Центры': 'Щелчок и рамка выделяют центры. Ctrl переключает выделение. Перетаскивание перемещает группу.',
            '+ Центр': 'Щелчок добавляет центр. Положение можно проверить перед экспортом.',
            'Перенос': 'Перетащите деталь. Esc отменяет жест.',
            'Поворот': 'Поверните деталь перетаскиванием вокруг выбранного центра. Esc отменяет жест.',
            'Центр вращения': 'Щёлкните для установки центра вращения.',
            'Ноль': 'Щёлкните для установки нуля. X вправо, Y вверх.',
        }
        mode = self.mode.get()
        if mode in ('Узлы', 'Объекты', 'Участки'):
            self.selected = ({('object', i) for i in self.object_indices()} |
                             {key for key in self.selected if key[0] in ('legacy','filled')})
        else:
            self.selected.clear()
        self.status.set(self.selection_text() or hints[mode] + ' Колесо — масштаб, СКМ — панорама.')
        self.canvas.focus_set()
        self.draw()

    @staticmethod
    def display_points(c):
        try:
            return curves.flatten(c)
        except ValueError:
            return c['nodes'] + (c['nodes'][:1] if c['closed'] else [])

    def selection_text(self):
        centers = self.selected_groups('center')
        if centers:
            return (f'Выбран самостоятельный центр № {next(iter(centers))+1}.' if len(centers) == 1
                    else f'Выбрано самостоятельных центров: {len(centers)}.')
        legacy = self.selected_groups('legacy')
        if legacy:
            return f'Группа по контуру {next(iter(legacy))+1} · без геометрии. Доступно «Создать путь по порядку центров…».'
        fills = self.selected_groups('filled')
        if fills:
            if len(fills) > 1:
                return f'Выбрано групп заполнения: {len(fills)}.'
            group = self.project['fill_groups'][next(iter(fills))]
            return f'Группа заполнения «{group["name"]}» · {len(group["centers"])} проколов.'
        indexes = self.object_indices()
        if not indexes:
            return ''
        paths = [(n,i,item) for n,(i,item) in enumerate(workflow.paths(self.project),1) if i in indexes]
        if len(indexes) != 1:
            return f'Выбрано объектов: {len(indexes)}, из них путей проколов: {len(paths)}.'
        if not paths:
            return f'Геометрический контур {next(iter(indexes))+1}.'
        number,i,item = paths[0]
        title = item.get('name',f'Путь {number}')
        nodes = self.selected_groups('node').get(i)
        if nodes:
            return (f'{title} · выбран узел № {next(iter(nodes))+1}.' if len(nodes) == 1
                    else f'{title} · выбрано узлов: {len(nodes)}.')
        if i in self.selected_groups('segment'):
            return f'{title} · выбран участок.'
        return f'{title} · {len(item["punch"]["centers"])} проколов. Центры редактируются через форму пути.'

    def describe_selection(self):
        self.status.set(self.selection_text() or 'Выделение снято.')

    def line_hits(self, q, radius):
        hits = {}
        for i,item in enumerate(self.project['paths']):
            curve = item['curve']
            if len(curve['nodes']) == 1:
                distance = math.dist(q,curve['nodes'][0])
                if distance <= radius:
                    hits[i] = distance,None
            for j,segment in enumerate(curve['segments']):
                a,b = curves.ends(curve,j)
                if segment['type'] == 'line' and any(
                        not min(u,v)-radius <= w <= max(u,v)+radius for u,v,w in zip(a,b,q)):
                    continue
                t = curves.nearest(curve,j,q)
                distance = math.dist(q,curves.at(curve,j,t))
                if distance <= radius and (i not in hits or distance < hits[i][0]):
                    hits[i] = distance,j
        return hits

    def punch_hits(self,q):
        radius = (marker_radius(self.project['diameter'],self.scale)+CENTER_PICK_PAD_PX)/self.scale
        return self.path_center_index.hits(self.project['paths'],q,radius)

    def legacy_hit(self,q):
        refs = tuple((i,g['centers']) for i,g in enumerate(self.project['contour_groups']))
        radius = (marker_radius(self.project['diameter'],self.scale)+CENTER_PICK_PAD_PX)/self.scale
        hits = self.legacy_center_index.group_hits(refs,q,radius)
        return ('legacy',min(hits,key=hits.get)) if hits else None

    def object_hits(self, q, *, stable=False):
        paths = self.project['paths']
        lines = self.line_hits(q,OBJECT_PICK_PX/self.scale)
        centers = self.punch_hits(q)
        selected = set() if stable else self.object_indices()
        # A visible generated marker belongs to its path. Equal line hits favor the path over its source copy.
        return sorted(lines.keys() | centers.keys(), key=lambda i: (
            (0,centers[i],i not in selected,i) if i in centers else
            (1,lines[i][0],'punch' not in paths[i],i not in selected,i)))

    def segment_hit(self,q):
        selected = self.object_indices()
        paths = self.project['paths']
        hits = [(i,d,j) for i,(d,j) in self.line_hits(q,OBJECT_PICK_PX/self.scale).items()]
        if hits:
            i,_,j = min(hits,key=lambda entry: (entry[0] not in selected,entry[1],
                                                'punch' not in paths[entry[0]],entry[0]))
            return ('object',i) if j is None else ('segment',i,j)
        return None

    def node_hit(self,q,mode):
        selected = self.object_indices()
        hits = []
        for i in sorted(selected):
            c = self.project['paths'][i]['curve']
            if mode == 'Узлы':
                hits.extend((math.dist(q,p),('node',i,j)) for j,p in enumerate(c['nodes']))
            for j in self.selected_groups('segment').get(i, ()):
                section = c['segments'][j]
                if section['type'] == 'cubic':
                    hits.extend((math.dist(q,section[k]),('handle',i,j,k)) for k in ('c1','c2'))
        distance,key = min(hits,default=(math.inf,None))
        return key if distance <= 7/self.scale else None

    def near(self, q, mode):
        paths = self.project['paths']
        if mode == 'Центры':
            i = self.center_index.nearest(self.project['centers'],q,7/self.scale)
            if i is not None:
                return 'center',i
            hits = self.punch_hits(q)
            return ('object',min(hits,key=hits.get)) if hits else None
        if mode in ('Узлы','Участки'):
            hit = self.node_hit(q,mode) or self.segment_hit(q)
            if hit:
                return hit
            if mode == 'Узлы':
                hits = self.punch_hits(q)
                if hits:
                    return 'object',min(hits,key=hits.get)
                return self.legacy_hit(q)
            return None
        if mode == 'Объекты':
            hits = self.object_hits(q)
            if hits:
                return 'object',hits[0]
            if legacy := self.legacy_hit(q):
                return legacy
            point = studio.Point(q)
            interiors = []
            for i,item in enumerate(paths):
                curve = item['curve']
                if curve['closed']:
                    points = self.display_points(curve)
                    if len(points) >= 4:
                        polygon = studio.Polygon(points)
                        if polygon.contains(point):
                            interiors.append((polygon.area,i))
            if interiors:
                return 'object',min(interiors)[1]
        return None

    def press(self, e):
        self.canvas.focus_set()
        self.fill_issues.clear()
        mode = self.mode.get()
        q = self.world(e.x,e.y)
        if mode == 'Обводка':
            for i,point in enumerate(self.trace['nodes']):
                if math.dist(q,point)*self.scale < 5:
                    self.selected = {('trace',i)}
                    self.draw()
                    return 'break'
            self.ready()
            self.trace = click_trace.add_click(self.trace,q,False)
            self.selected.clear()
            self.draw()
            return 'break'
        if mode == 'Центр вращения':
            self.pivot = q
            self.draw()
            return 'break'
        if mode in ('Ноль', '+ Центр'):
            p = self.snapshot()
            if mode == 'Ноль':
                p['origin'] = list(q)
            else:
                if studio.total_centers(p) >= studio.LIMIT:
                    raise ValueError(studio.LIMIT_ERROR)
                p['centers'].append(list(q))
                studio.invalidate(p, geometry=True)
            self.commit(p)
            return 'break'
        if mode in ('Перенос','Поворот'):
            self.ready()
            if mode == 'Поворот' and self.pivot is None:
                raise ValueError('Сначала установите центр вращения.')
            hit = None
        else:
            hit = self.near(q,mode)
        ctrl = bool(e.state & 4)
        if mode == 'Центры' and hit and hit[0] == 'object':
            mode = 'Объекты'
            self.mode.set(mode)
            self.selected.clear()
        if mode == 'Объекты' and e.state & 1:
            candidates = self.object_hits(q,stable=True)
            if candidates:
                current = next((i for i in candidates if ('object',i) in self.selected), None)
                hit = ('object', candidates[(candidates.index(current)+1) % len(candidates)] if current is not None
                                          else candidates[0])
        if hit and hit[0] != 'handle':
            if ctrl:
                if hit[0] in ('node', 'segment'):
                    self.selected.discard(('object',hit[1]))
                self.selected.symmetric_difference_update({hit})
            elif hit not in self.selected:
                self.selected = {hit}
        self.gesture = dict(pixel=(e.x,e.y), start=q, hit=hit, ctrl=ctrl, mode=mode)
        self.draw()
        if hit:
            self.describe_selection()

    def motion(self,e):
        g = self.gesture
        if not g or g.get('ctrl') and g['hit']:
            return
        x,y = g['pixel']
        if (math.hypot(e.x-x,e.y-y) < 3 and self.preview is None and not g.get('box')
                and 'center_delta' not in g):
            return
        q = self.world(e.x,e.y)
        dx,dy = q[0]-g['start'][0], q[1]-g['start'][1]
        hit, mode = g['hit'], g['mode']
        if hit is None and mode not in ('Перенос','Поворот'):
            if hit is None:
                g['box'] = e.x,e.y
                self.canvas.delete('selection-box')
                self.canvas.create_rectangle(*g['pixel'],*g['box'],outline='#c00020',
                                             dash=(4,3),tags='selection-box')
            return
        if self.worker or hit and (hit[0] in ('legacy','filled') or mode == 'Узлы' and hit[0] == 'object'):
            return
        if hit and hit[0] == 'center':
            first = 'center_delta' not in g
            g['center_delta'] = dx,dy
            if first:
                self.draw()
            elif not self.center_canvas.move_selection((self.scale,self.x0,self.y0),
                                                       (dx*self.scale,-dy*self.scale)):
                self.request_draw()
            return
        memo = {}
        if mode not in ('Перенос', 'Поворот'):
            fixed = [self.project['centers'], self.project['contour_groups'],
                     *(item['punch']['centers'] for _, item in workflow.paths(self.project))]
            memo.update((id(value), value) for value in fixed)
        p = deepcopy(self.project, memo)
        if mode == 'Перенос':
            studio.transform(p,dx,dy,preview=True)
            self.preview = p
            last_x,last_y = g.get('translated',g['pixel'])
            g['translated'] = e.x,e.y
            self.canvas.itemconfigure('route',state='hidden')
            self.canvas.move('detail',e.x-last_x,e.y-last_y)
            return
        elif mode == 'Поворот':
            x,y = self.pivot
            a,b = g['start']
            angle = math.degrees(math.atan2(q[1]-y,q[0]-x)-math.atan2(b-y,a-x))
            studio.transform(p,0,0,angle,self.pivot,preview=True)
        else:
            items = p['paths']
            if hit[0] == 'object':
                indexes = self.object_indices()
                self.geometry_change(p, indexes)
                for i in indexes:
                    c = items[i]['curve']
                    items[i]['curve'] = curves.edit_curve(c, moves={
                        j: (x+dx,y+dy) for j,(x,y) in enumerate(c['nodes'])})
            elif hit[0] == 'node':
                moves = defaultdict(dict)
                for i, nodes in self.selected_groups('node').items():
                    for j in nodes:
                        x,y = items[i]['curve']['nodes'][j]
                        moves[i][j] = x+dx,y+dy
                self.geometry_change(p,set(moves))
                for i,positions in moves.items():
                    items[i]['curve'] = curves.edit_curve(items[i]['curve'], moves=positions)
            else:
                _,i,j,*key = hit
                self.geometry_change(p,{i})
                c = items[i]['curve']
                if key:
                    items[i]['curve'] = curves.edit_curve(c,handle=(j,key[0],q))
                else:
                    if c['segments'][j]['type'] == 'line':
                        c = curves.edit_curve(c,convert=(j,'cubic',None))
                    anchored = g.setdefault('parameter', curves.nearest(c,j,g['start']))
                    items[i]['curve'] = self.bend(c,j,anchored,dx,dy,q)
        self.preview = p
        self.draw()

    @staticmethod
    def bend(c,j,t,dx,dy,q):
        if c['segments'][j]['type'] == 'arc':
            bulge = curves.bend(c,j,q)
            c['segments'][j] = dict(type='arc',bulge=bulge) if abs(bulge) > 1e-9 else dict(type='line')
            return c
        t = min(.98,max(.02,t))
        weight = 3*t*(1-t)
        part = c['segments'][j]
        for key in ('c1','c2'):
            x,y = part[key]
            part[key] = [x+dx/weight,y+dy/weight]
        c['smooth'] = [i for i in c['smooth'] if i not in (j,(j+1)%len(c['nodes']))]
        return c

    def release(self,e):
        g,self.gesture = self.gesture,None
        if not g:
            return
        if 'center_delta' in g:
            dx,dy = self.world(e.x,e.y)
            dx,dy = dx-g['start'][0],dy-g['start'][1]
            if self.worker or not (dx or dy):
                self.draw()
                return
            p = self.snapshot()
            for kind,i,*_ in self.selected:
                if kind == 'center':
                    x,y = p['centers'][i]
                    p['centers'][i] = [x+dx,y+dy]
            studio.invalidate(p, geometry=True)
            self.commit(p,keep=True)
        elif self.preview is not None:
            self.commit(self.preview, keep=True)
            if g['hit'] and g['hit'][0] in ('segment','handle','node','object'):
                self.diagnose_edited({g['hit'][1]} | set(self.selected_groups('node')))
        elif g.get('box'):
            q = self.world(e.x,e.y)
            a,b = g['start']
            lowx,highx = sorted((a,q[0]))
            lowy,highy = sorted((b,q[1]))

            def inside(q):
                return lowx <= q[0] <= highx and lowy <= q[1] <= highy

            found = set()
            mode = g['mode']
            if mode == 'Центры':
                found = {('center',int(i)) for i in self.center_index.box(
                    self.project['centers'],lowx,lowy,highx,highy)}
            else:
                for i,item in enumerate(self.project['paths']):
                    c = item['curve']
                    if mode == 'Объекты' and all(inside(p) for p in self.display_points(c)):
                        found.add(('object',i))
                    elif mode == 'Узлы' and i in self.object_indices():
                        found.update(('node',i,j) for j,p in enumerate(c['nodes']) if inside(p))
                    elif mode == 'Участки':
                        found.update(('segment',i,j) for j in range(len(c['segments']))
                                     if all(inside(p) for _,p in curves.sample_segment(c,j)))
            self.selected = self.selected ^ found if g['ctrl'] else found
            self.draw()
            self.describe_selection()
        elif not g['ctrl'] and (not g['hit'] or g['mode'] == 'Объекты'):
            selected = {g['hit']} if g['hit'] else set()
            if selected != self.selected:
                self.selected = selected
                self.draw()
                self.describe_selection()

    def double(self,e):
        if getattr(e,'state',0) & 4 or self.mode.get() not in ('Узлы','Участки'):
            return self.press(e)
        q = self.world(e.x,e.y)
        if self.node_hit(q,self.mode.get()):
            return self.press(e)
        hit = self.segment_hit(q)
        if hit and hit[0] == 'segment':
            _,i,j = hit
            p = self.snapshot()
            self.geometry_change(p,{i})
            c = p['paths'][i]['curve']
            c = curves.edit_curve(c,insert=(j,q))
            if 'round_nodes' in c:
                c['round_nodes'] = [n+(n>j) for n in c['round_nodes']]
            p['paths'][i]['curve'] = c
            self.gesture = None
            self.commit(p)
            self.selected = {('node',i,j+1)}
            self.draw()
            self.describe_selection()
        return 'break'

    def right(self,e):
        self.canvas.focus_set()
        if self.mode.get() == 'Обводка':
            self.ready()
            self.trace = click_trace.add_click(self.trace,self.world(e.x,e.y),True)
            self.selected.clear()
            self.draw()
        else:
            q = self.world(e.x,e.y)
            mode = self.mode.get()
            hit = self.near(q, mode if mode in ('Объекты','Узлы','Участки') else 'Объекты')
            if hit and hit[0] != 'handle' and hit not in self.selected:
                self.selected = {hit}
                self.draw()
            if hit:
                self.describe_selection()
            self.context.tk_popup(e.x_root,e.y_root)
        return 'break'

    def escape(self,e=None):
        self.gesture = self.preview = None
        self.trace = curves.empty_curve()
        self.draw()
        return 'break'

    def backspace(self,e=None):
        if self.trace['nodes']:
            c = self.trace
            c['nodes'].pop()
            if c['segments']:
                c['segments'].pop()
            self.trace = click_trace.interpolate(c,{i for i in click_trace.round_nodes(c) if i < len(c['nodes'])})
            self.selected.clear()
            self.draw()
        return 'break'

    def finish_trace(self,e=None, *, closed=True):
        if self.trace['nodes']:
            p = self.snapshot()
            if not closed and len(self.trace['nodes']) < 2:
                raise ValueError('Для открытой линии нужны как минимум два узла.')
            p['paths'].append(studio.obj(click_trace.finish_clicks(self.trace) if closed else self.trace))
            self.trace = curves.empty_curve()
            self.commit(p)
            self.diagnose_edited([len(p['paths'])-1])
            self.select_object(len(p['paths'])-1)
        return 'break'

    def toggle(self,e=None):
        trace_nodes = {i for kind,i,*rest in self.selected if kind == 'trace'}
        if trace_nodes:
            self.trace = click_trace.toggle_nodes(self.trace,trace_nodes)
            self.draw()
        elif self.mode.get() == 'Узлы':
            p = self.snapshot()
            groups = self.selected_groups('node')
            self.geometry_change(p,groups)
            for i,nodes in groups.items():
                item = p['paths'][i]
                item['curve'] = click_trace.toggle_nodes(item['curve'],nodes)
            self.commit(p,keep=True)
        return 'break'

    def selected_groups(self, kind):
        groups = defaultdict(set)
        for tag,i,*rest in self.selected:
            if tag == kind:
                groups[i].update(rest)
        return groups

    def geometry_change(self,p,indices):
        if not any(p['paths'][i]['role'] != 'unassigned' for i in indices):
            return
        if p['offset']:
            raise ValueError('Сначала уберите зависимый отступ через меню «Деталь». Центры сохранятся.')
        studio.invalidate(p,geometry=True)

    def delete(self,e=None):
        if self.trace['nodes']:
            return self.backspace()
        p = self.snapshot()
        if not self.selected:
            return 'break'
        if selected := self.selected_groups('filled'):
            p['fill_groups'] = [g for i,g in enumerate(p['fill_groups']) if i not in selected]
            self.commit(p)
            return 'break'
        if self.selected_groups('legacy'):
            self.describe_selection()
            return 'break'
        centers, objects = self.selected_groups('center'),self.selected_groups('object')
        nodes, segments = self.selected_groups('node'),self.selected_groups('segment')
        if self.mode.get() == 'Узлы' and (objects or segments):
            for i in self.object_indices():
                if 'punch' in p['paths'][i]:
                    objects.pop(i,None)
                    segments.pop(i,None)
            if not (centers or objects or nodes or segments):
                self.status.set('В режиме «Точки» выберите узел пути. Для удаления пути целиком используйте «Стрелку».')
                return 'break'
        if centers:
            p['centers'] = [q for i,q in enumerate(p['centers']) if i not in centers]
            studio.invalidate(p,geometry=True)
        self.geometry_change(p,set(objects)|set(nodes)|set(segments))
        for i, removed in nodes.items():
            c = p['paths'][i]['curve']
            keep_count = len(c['nodes'])-len(removed)
            if 'punch' in p['paths'][i] and keep_count < (3 if c['closed'] else 2):
                raise ValueError('Останется слишком мало узлов для пути. Сохранён прежний вариант.')
            if not keep_count:
                objects[i] = set()
                continue
            remaining = [j for j in range(len(c['nodes'])) if j not in removed]
            for j,s in enumerate(c['segments']):
                if j in removed or (j+1)%len(c['nodes']) in removed:
                    c['segments'][j] = {'type':'line'}
            c = curves.edit_curve(c,remove=removed)
            if c['closed'] and keep_count < 3:
                c['closed'] = False
                del c['segments'][max(0, keep_count-1):]
                p['paths'][i]['role'] = 'unassigned'
            self.clean_smooth(c)
            if 'round_nodes' in c:
                c['round_nodes'] = [k for k,j in enumerate(remaining) if j in c['round_nodes']]
            c.pop('seam',None)
            p['paths'][i]['curve'] = c
        extra = defaultdict(list)
        for i, removed in segments.items():
            item = p['paths'][i]
            c = item['curve']
            objects[i] = set()
            order = list(range(len(c['segments'])))
            if c['closed']:
                start = min(removed)+1
                order = order[start:]+order[:start]
            chain = []
            for j in order+[None]:
                if j is None or j in removed:
                    if chain:
                        indexes = chain+[(chain[-1]+1)%len(c['nodes'])]
                        piece = dict(nodes=[c['nodes'][k] for k in indexes], closed=False,
                                     segments=[c['segments'][k] for k in chain], smooth=[])
                        obj = dict(item,curve=piece,role='unassigned')
                        if 'punch' in obj:
                            obj['punch'] = dict(obj['punch'], id=uuid4().hex, start=0, omit_end=False)
                            obj['punch'].pop('centers')
                        extra[i].append(obj)
                        chain = []
                else:
                    chain.append(j)
        p['paths'] = [piece for i, item in enumerate(p['paths'])
                      for piece in (extra[i] if i in objects else [item])]
        self.commit(p)
        return 'break'

    @staticmethod
    def clean_smooth(c):
        c['smooth'] = [n for n in c['smooth'] if len(curves.adjacent_handles(c,n)) == 2]

    def convert(self,kind):
        selected = self.selected_groups('segment')
        if not selected:
            raise ValueError('Щёлкните по участку в режиме «Точки» или «Участки».')
        value = None
        if kind == 'arc':
            angle = simpledialog.askfloat('Дуга', 'Угол дуги, градусы (знак задаёт направление)', initialvalue=90,
                                          minvalue=-350,maxvalue=350,parent=self.root)
            if angle is None:
                return
            if not angle:
                raise ValueError('Угол дуги должен отличаться от нуля.')
            value = math.tan(math.radians(angle)/4)
        p = self.snapshot()
        self.geometry_change(p,selected)
        for i, indices in selected.items():
            c = p['paths'][i]['curve']
            for j in sorted(indices,reverse=True):
                old_count = len(c['nodes'])
                c = curves.edit_curve(c,convert=(j,kind,value))
                if 'round_nodes' in c:
                    c['round_nodes'] = [n+(len(c['nodes'])-old_count if n>j else 0) for n in c['round_nodes']]
            p['paths'][i]['curve'] = c
        self.commit(p,keep=True)

    def split(self):
        groups = self.selected_groups('node')
        if sum(map(len,groups.values())) != 1:
            raise ValueError('Выберите один узел.')
        i, nodes = next(iter(groups.items()))
        p = self.snapshot()
        self.geometry_change(p,{i})
        item = p['paths'][i]
        pieces = curves.cut_curve(item['curve'], next(iter(nodes)), allow_seam=True)
        objects = [dict(item, curve=c, role='unassigned') for c in pieces]
        if 'punch' in item:
            original = item['punch']
            if original['reverse']:
                objects.reverse()
            for n, obj in enumerate(objects):
                # The next path owns the shared split junction.
                obj['punch'] = dict(original, id=uuid4().hex, start=0,
                                    omit_end=n == 0 or original.get('omit_end', False))
                obj['punch'].pop('centers')
        p['paths'][i:i+1] = objects
        self.commit(p)
        self.select_object(i)

    def join(self):
        p = self.snapshot()
        selected = self.selected_groups('node')
        objects = self.selected_groups('object')
        if not selected and not objects:
            raise ValueError('Выберите концы двух линий или открытые линии целиком.')
        self.geometry_change(p,set(selected)|set(objects))
        if selected:
            ends = [(i,j) for i,nodes in selected.items() for j in nodes]
            if len(ends) != 2:
                raise ValueError('Выберите два конечных узла.')
            for i,j in ends:
                c = p['paths'][i]['curve']
                if c['closed'] or j not in (0,len(c['nodes'])-1):
                    raise ValueError('Соединение доступно для концов открытых линий.')
        else:
            if not all(not p['paths'][i]['curve']['closed'] for i in objects):
                raise ValueError('Выберите открытые объекты.')
            if len(objects) > 2:
                if any('punch' in p['paths'][i] for i in objects):
                    raise ValueError('Соединяйте пути проколов попарно с предпросмотром.')
                self.join_chain(p,objects)
                return
            ends = [(i,len(p['paths'][i]['curve']['nodes'])-1) for i in objects]
            if len(ends) == 1:
                ends.append((ends[0][0],0))
            else:
                i,k = objects
                a,b = p['paths'][i]['curve']['nodes'],p['paths'][k]['curve']['nodes']
                j,l = min(((j,l) for j in (0,len(a)-1) for l in (0,len(b)-1)),key=lambda v: math.dist(a[v[0]],b[v[1]]))
                ends = [(i,j),(k,l)]
        (i,j),(k,l) = sorted(ends)
        first, second = p['paths'][i], p['paths'][k]
        c = first['curve']
        if ('punch' in first) != ('punch' in second):
            raise ValueError('Выберите два обычных объекта или два пути проколов.')
        gap = math.dist(c['nodes'][j], second['curve']['nodes'][l])
        options = first.get('punch')
        if i == k:
            if c['nodes'][0] == c['nodes'][-1]:
                c['nodes'].pop()
            else:
                c['segments'].append(dict(type='line'))
            c['closed'] = True
            c.pop('seam',None)
            self.clean_smooth(c)
        else:
            d = second['curve']
            if j == 0:
                c = curves.reverse_curve(c)
            if l != 0:
                d = curves.reverse_curve(d)
            first['curve'] = self.concat(c,d)
            p['paths'].pop(k)
        if options:
            # The first path in sequence supplies the step and distribution.
            options.update(start=0, reverse=False, omit_end=False)
        if gap or options:
            workflow.update(p, self.project, studio.LIMIT)
            prior = self.selected
            self.selected = {('object', i)}
            self.preview = p
            try:
                self.draw()
                description = f'Расстояние между концами: {gap:.3f} мм.'
                if gap:
                    description += '\nБудет добавлен прямой участок между выбранными концами.'
                if options:
                    mode = 'равномерно' if options['mode'] == 'uniform' else 'точный шаг'
                    description += (f'\nПараметры первого пути: {options["step"]:g} мм, {mode}. '
                                    f'Результат: {len(options["centers"])} проколов.')
                choice = self.choose('Предпросмотр соединения', [], description, ('Применить', 'Отмена'))
            finally:
                self.preview = None
                self.selected = prior
                self.draw()
            if choice != 0:
                return
        self.commit(p)
        self.select_object(i)

    @staticmethod
    def concat(a,b):
        coincident = a['nodes'][-1] == b['nodes'][0]
        shift = len(a['nodes']) - int(coincident)
        return dict(nodes=a['nodes']+b['nodes'][int(coincident):],closed=False,
                    smooth=a['smooth'] + [n+shift for n in b['smooth']],
                    segments=a['segments']+([] if coincident else [dict(type='line')])+b['segments'])

    def join_chain(self,p,objects):
        items = p['paths']
        first,*rest = sorted(objects)
        c = items[first]['curve']
        tolerance = .02
        for _ in range(len(rest)):
            matches = []
            for i in rest:
                d = items[i]['curve']
                for reverse_a,point in [(False,c['nodes'][-1]),(True,c['nodes'][0])]:
                    for reverse_b,end in [(False,d['nodes'][0]),(True,d['nodes'][-1])]:
                        distance = math.dist(point,end)
                        if distance <= tolerance:
                            matches.append((distance,i,reverse_a,reverse_b))
            if not matches:
                raise ValueError('Выделенные линии не образуют одну цепочку. Проверьте разрывы (допуск 0,02 мм).')
            _,i,rev_a,rev_b = min(matches)
            d = items[i]['curve']
            c = self.concat(curves.reverse_curve(c) if rev_a else c,curves.reverse_curve(d) if rev_b else d)
            rest.remove(i)
        if math.dist(c['nodes'][0],c['nodes'][-1]) <= tolerance:
            if c['nodes'][0] == c['nodes'][-1]:
                c['nodes'].pop()
            else:
                c['segments'].append(dict(type='line'))
            c['closed'] = True
        items[first]['curve'] = c
        p['paths'] = [item for i,item in enumerate(items) if i == first or i not in objects]
        self.commit(p)

    def role(self,role):
        selected = self.selected_groups('object')
        if not selected or role == 'outer' and len(selected) != 1:
            raise ValueError('Выберите объект в режиме «Объекты». Для внешнего контура нужен один объект.')
        p = self.snapshot()
        affected = set(selected)
        if role == 'outer':
            affected.update(i for i,o in enumerate(p['paths']) if o['role'] == 'outer')
        self.geometry_change(p,affected)
        if role != 'unassigned' and any('punch' in p['paths'][i] for i in selected):
            raise ValueError('Для рабочей области выберите обычный контур.')
        for i in affected:
            p['paths'][i]['role'] = role if i in selected else 'unassigned'
        studio.invalidate(p,geometry=True)
        self.commit(p,keep=True)
        try:
            studio.outline(p)
        except ValueError as exc:
            self.status.set(str(exc))

    def check_area(self):
        region = studio.area(self.project)
        self.status.set(f'Область замкнута · {region.area:.2f} мм² · вырезов {len(region.interiors)}')

    def offset_settings(self, cutouts, initial):
        target, outer_value, inner_value, selected, sides = initial
        dialog = tk.Toplevel(self.root)
        dialog.title('Отступ от исходных границ')
        dialog.transient(self.root)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill='both', expand=True)
        mode = tk.StringVar(value=target)
        result = []
        for key, label in (('outer','Только внешний контур'), ('inner','Только внутренние контуры'),
                           ('both','Внешний и внутренние контуры')):
            ttk.Radiobutton(frame, text=label, variable=mode, value=key).pack(anchor='w')

        def distance_controls(title, directions, current):
            section = ttk.LabelFrame(frame, text=title, padding=8)
            section.pack(fill='x', pady=(8,0))
            direction = ttk.Combobox(section, state='readonly', values=directions, width=28)
            direction.current(int(current < 0))
            direction.grid(row=0, column=0, sticky='w')
            ttk.Label(section, text='мм').grid(row=0, column=2, padx=4)
            amount = ttk.Entry(section, width=10)
            amount.insert(0, str(abs(current)))
            amount.grid(row=0, column=1, padx=5)
            return section, direction, amount

        external, external_direction, external_amount = distance_controls(
            'Внешняя граница', ('Расширить внешнюю границу','Уменьшить внешнюю границу'), outer_value)
        entries = {}
        for row, (i, value) in enumerate(sides.items(), 1):
            ttk.Label(external, text=f'Сторона {i+1}: + расширить / − уменьшить').grid(row=row, column=0, sticky='w')
            entry = ttk.Entry(external, width=10)
            entry.insert(0, str(value))
            entry.grid(row=row, column=1, padx=5)
            entries[i] = entry
        internal, internal_direction, internal_amount = distance_controls(
            'Вырезы', ('Увеличить отверстие','Уменьшить отверстие'), inner_value)
        holes = tk.Listbox(internal, exportselection=False, selectmode='multiple',
                           height=min(6, max(1, len(cutouts))))
        holes.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(6,0))
        scroll = ttk.Scrollbar(internal, command=holes.yview)
        scroll.grid(row=1, column=2, sticky='ns', pady=(6,0))
        holes.configure(yscrollcommand=scroll.set)
        for i, index in enumerate(cutouts):
            holes.insert('end', f'Вырез № {i+1} · объект № {index+1}')
        for i in selected:
            holes.selection_set(i)
        all_holes = ttk.Button(internal, text='Все вырезы', command=lambda: holes.selection_set(0,'end'))
        all_holes.grid(row=2, column=0, sticky='w', pady=4)
        none_holes = ttk.Button(internal, text='Снять выбор', command=lambda: holes.selection_clear(0,'end'))
        none_holes.grid(row=2, column=1, sticky='e', pady=4)
        if not cutouts:
            ttk.Label(internal, text='В исходной области нет вырезов.').grid(row=3, column=0, sticky='w')
        status = ttk.Label(frame, wraplength=460)
        status.pack(anchor='w', pady=4)

        def update(*_):
            external_state = 'disabled' if mode.get() == 'inner' else 'normal'
            internal_state = 'normal' if cutouts and mode.get() != 'outer' else 'disabled'
            for entry in (external_amount, *entries.values()):
                entry.configure(state=external_state)
            for widget in (internal_amount, holes, all_holes, none_holes):
                widget.configure(state=internal_state)
            external_direction.configure(state='readonly' if external_state == 'normal' else 'disabled')
            internal_direction.configure(state='readonly' if internal_state == 'normal' else 'disabled')

        def number(text):
            value = float(text.replace(',', '.'))
            if not math.isfinite(value):
                raise ValueError
            return value

        def signed(direction, amount):
            value = number(amount.get())
            if value < 0:
                raise ValueError
            return -value if direction.current() else value

        def accept(event=None):
            selected_holes = list(holes.curselection())
            target = mode.get()
            if target != 'outer' and not selected_holes:
                status.configure(text='Выберите хотя бы один вырез.')
                return
            try:
                outside = signed(external_direction, external_amount) if target != 'inner' else outer_value
                inside = signed(internal_direction, internal_amount) if target != 'outer' else inner_value
                side_values = sides if target == 'inner' else {
                    i:number(entry.get()) if entry.get().strip() else '' for i,entry in entries.items()}
            except ValueError:
                status.configure(text='Введите конечные числа. Для общей величины используйте число от нуля.')
                return
            result.append((target, outside, inside, selected_holes, side_values))
            dialog.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(fill='x')
        ttk.Button(buttons, text='Предпросмотр', command=accept).pack(side='left')
        ttk.Button(buttons, text='Отмена', command=dialog.destroy).pack(side='right')
        mode.trace_add('write', update)
        update()
        dialog.bind('<Return>', accept)
        dialog.bind('<Escape>', lambda e: dialog.destroy())
        dialog.grab_set()
        external_amount.focus_set()
        self.root.wait_window(dialog)
        return result[0] if result else None

    def offset(self):
        original = self.snapshot()
        outer = next((i for i,o in enumerate(original['paths']) if o['role'] == 'outer'), None)
        if outer is None:
            raise ValueError('Назначьте один внешний контур.')
        cutouts = [i for i,o in enumerate(original['paths']) if o['role'] == 'hole']
        previous = original['offset'] or {}
        selected = sorted(self.selected_groups('segment').get(outer, []))
        sides = previous.get('sides', {})
        hole_values = set(previous.get('hole_distances', {}).values())
        initial = ('outer', previous.get('distance', 0.),
                   hole_values.pop() if len(hole_values) == 1 else 0.,
                   list(range(len(cutouts))), {i:sides.get(str(i), '') for i in selected})
        while True:
            settings = self.offset_settings(cutouts, initial)
            if settings is None:
                return
            initial = settings
            mode, outer_distance, hole_distance, holes, side_values = settings
            use_outer = mode != 'inner'
            use_holes = holes if mode != 'outer' else []
            custom = {int(k):v for k,v in sides.items()} if use_outer and selected else {}
            if use_outer:
                for i, value in side_values.items():
                    custom.pop(i, None)
                    if value != '':
                        custom[i] = value
            candidate = deepcopy(original)
            studio.offset(candidate, outer_distance if use_outer else None, custom,
                          holes={i:hole_distance for i in use_holes})
            self.preview = candidate
            self.offset_preview = use_outer, set(use_holes)
            try:
                self.draw()
                touched = []
                if use_outer:
                    touched.append('Зелёная линия — новая внешняя граница.')
                if use_holes:
                    numbers = ', '.join(str(i+1) for i in use_holes)
                    touched.append(f'Синие линии — новые границы вырезов № {numbers}.')
                action = self.choose('Предпросмотр отступа', [],
                                     '\n'.join(touched + ['Серый пунктир — исходные затронутые границы.',
                                                         'Серые сплошные линии остаются без изменений.',
                                                         'Координаты центров сохранятся.']),
                                     ('Применить', 'Изменить параметры', 'Отмена'))
            finally:
                self.preview = self.offset_preview = None
            if action == 0:
                self.commit(candidate, keep=True)
                self.status.set('Отступ применён. Проверьте обычные центры для новой области или пересоздайте заполнение. '
                                'Группы по исходному контуру сохранены.')
                return
            self.draw()
            if action != 1:
                return

    def clear_offset(self):
        p = self.snapshot()
        if p['offset']:
            p['offset'] = None
            studio.invalidate(p,geometry=True)
            self.commit(p)

    def preview_transform(self,p,dx,dy,degrees=0,pivot=(0,0)):
        studio.transform(p,dx,dy,degrees,pivot)
        self.preview = p
        self.draw()
        accepted = messagebox.askokcancel('Предпросмотр детали','Применить преобразование?',parent=self.root)
        self.preview = None
        if accepted:
            self.commit(p,keep=True)
        else:
            self.draw()

    def move_exact(self):
        p = self.snapshot()
        values = self.ask('Перенос детали',[('ΔX, мм',0),('ΔY, мм',0)])
        if values:
            self.preview_transform(p,*map(float,values))

    def rotate_exact(self):
        p = self.snapshot()
        x,y = self.pivot or (0,0)
        values = self.ask('Поворот детали',[('Центр X, мм',x),('Центр Y, мм',y),('Угол против часовой, °',0)])
        if values:
            x,y,degrees = map(float,values)
            self.preview_transform(p,0,0,degrees,(x,y))

    def fill_work_area(self):
        p = self.snapshot()
        region = studio.area(p)
        old = p['fill'] or dict(px=5,py=5,sx=0,sy=0,clearance=2,stagger=False)
        values = self.ask('Перфорация внутри области',[
            ('Шаг X, мм',old['px']), ('Шаг Y, мм',old['py']), ('Смещение X, мм',old['sx']),
            ('Смещение Y, мм',old['sy']), ('Отступ центров, мм',old['clearance']),
            ('Схема (0 ряды / 1 шахматная)',int(old['stagger'])), ('Визуальный диаметр, мм',p['diameter'])])
        if not values:
            return
        px,py,sx,sy,clearance,stagger,diameter = map(float,values)
        if stagger not in (0,1) or not 0 < diameter <= 100:
            raise ValueError('Схема 0 или 1, диаметр больше нуля и до 100 мм.')
        config = dict(px=px,py=py,sx=sx,sy=sy,clearance=clearance,stagger=bool(stagger),
                      frame=old.get('frame',studio.IDENTITY))
        if p['centers'] and not messagebox.askokcancel('Пересоздать перфорацию',
                'Заменить обычные центры результатом заполнения? Группы по контуру сохранятся.',parent=self.root):
            return

        def apply(centers):
            p.update(centers=centers,fill=config,diameter=diameter,verified=True,route=None)
            self.commit(p)
            self.status.set(f'Заполнение завершено · {len(centers)} центров')

        available = studio.LIMIT - (studio.total_centers(p) - len(p['centers']))
        self.run('Заполнение · центры',lambda stop, report: studio.generate(region,config,stop,report,limit=available),apply)

    def verify(self):
        p = self.snapshot()

        def apply(_):
            p['verified'] = True
            self.commit(p,keep=True)
            self.status.set('Центры проверены для текущей области.')

        self.run('Проверка центров', lambda stop, report: studio.check_centers(p,stop,report), apply)

    def selected_outer(self, project):
        indices = self.selected_groups('object')
        if len(indices) != 1:
            raise ValueError('В режиме «Объекты» выберите один замкнутый внешний контур.')
        return contour_output.source_curve(project, next(iter(indices)))

    def contour_punches(self, defaults=(.4, 0, 1, 0)):
        project = self.snapshot()
        curve = self.selected_outer(project)
        values = self.ask('Проколы по внешнему контуру…', [
            ('Шаг, мм', defaults[0]),
            ('0 — Равномерно по замкнутому контуру, 1 — Точный шаг', defaults[1]),
            ('Номер начального узла (с 1)', defaults[2]),
            ('0 — по ходу контура, 1 — в обратную сторону', defaults[3])])
        if not values:
            return
        step, mode, start, reverse = float(values[0]), int(values[1]), int(values[2]), int(values[3])
        if mode not in (0, 1) or reverse not in (0, 1):
            raise ValueError('Укажите 0 или 1 для режима и направления.')
        previous_count = studio.total_centers(project)

        def apply(group):
            project['contour_groups'].append(group)
            self.preview = project
            try:
                self.draw()
                count = len(group['centers'])
                choice = self.choose('Предпросмотр проколов', [], (
                    f'Новых центров: {count}\n'
                    f'Всего в проекте: {previous_count + count} из {studio.LIMIT}\n'
                    f'Шаг: {group["actual_step"]:.6g} мм\n'
                    f'Интервал замыкания: {group["closure"]:.6g} мм'),
                    ('Применить', 'Изменить параметры', 'Отмена'))
            finally:
                self.preview = None
            if choice == 0:
                self.commit(project, keep=True)
            else:
                self.draw()
                if choice == 1:
                    self.root.after_idle(self.safe(lambda: self.contour_punches((step, mode, start, reverse))))

        self.run('Проколы по внешнему контуру', lambda stop, report: contour_output.contour_group(
            curve, step, ('uniform','exact')[mode], start-1, bool(reverse), studio.LIMIT-previous_count, stop), apply)

    @staticmethod
    def group_labels(project):
        return [f'Группа {i} · По контуру · {len(group["centers"])} проколов'
                for i, group in enumerate(project.get('contour_groups', []), 1)]

    def remove_contour_group(self):
        project = self.snapshot()
        labels = self.group_labels(project)
        if not labels:
            raise ValueError('В проекте нет групп проколов по контуру.')
        index = self.choose('Удалить группу проколов', labels, buttons=('Удалить', 'Отмена'))
        if index is not None:
            project['contour_groups'].pop(index)
            self.commit(project)

    def simple_search(self):
        p = self.snapshot()
        targets = self.route_targets(p)
        if targets is None:
            return
        if targets:
            self.route_fill_groups(p, targets)
            return

        def apply(record):
            p['route'] = record
            self.commit(p, keep=True)
            self.status.set('Сохранён простой маршрут ближайшего соседа.')

        self.run('Простой маршрут', lambda stop, report: studio.simple_route(p['centers'], stop, report), apply)

    def draw_free_route(self, route, origin):
        run = [route[0]]
        for a,b in zip(route,route[1:]):
            if is_travel(a,b):
                if len(run) > 1:
                    self.line(run,fill='#9caab4',tags='route')
                run = [b]
                self.line([a,b], fill='#8360a8', dash=(4,3),tags='route')
            elif not self.only_travel.get():
                run.append(b)
        if len(run) > 1:
            self.line(run,fill='#9caab4',tags='route')
        for a,b in [(origin,route[0]),(route[-1],origin)]:
            self.line([a,b], fill='#006196', dash=(3,3),tags='route')

    def diameter(self):
        p = self.snapshot()
        value = simpledialog.askfloat('Визуальный диаметр','Диаметр, мм',initialvalue=p['diameter'],
                                      minvalue=.001,maxvalue=100,parent=self.root)
        if value is not None:
            p['diameter'] = value
            self.commit(p,keep=True)

    def search(self):
        p = self.snapshot()
        targets = self.route_targets(p)
        if targets is None:
            return
        if targets:
            variants, seconds = p['search']
            values = self.ask('Оптимизация групп заполнения', [
                ('Максимум вариантов на группу', variants), ('Лимит времени на группу, с', seconds)])
            if values:
                self.route_fill_groups(p, targets, (int(values[0]), float(values[1])))
            return
        if len(p['centers']) > MAX_OPTIMIZED:
            raise ValueError('Оптимизация доступна до 10 000 обычных центров. Выберите простой маршрут.')
        variants,seconds = p['search']
        values = self.ask('Оптимизация', [('Максимум вариантов',variants),('Лимит времени, с',seconds)])
        if not values:
            return
        variants,seconds = int(values[0]),float(values[1])
        points = list(map(tuple,p['centers']))
        stored = p['route']
        previous = SearchResult(**dict(stored,route=list(map(tuple,stored['route'])),best=tuple(stored['best']),
                                       baseline=tuple(stored['baseline']))) if stored and stored.get('method') != 'simple' else None

        def apply(result):
            if result.cancelled:
                return
            if self.project != p:
                self.status.set('Проект изменился. Результат поиска не применён.')
                return
            record = asdict(result)
            for key in ('baseline','best'):
                record[key] = list(record[key])
            record['route'] = [list(q) for q in record['route']]
            p.update(route=record,search=[variants,seconds])
            self.commit(p,keep=True)
            self.status.set(f'Сохранён лучший полный маршрут · вариантов {result.variants}/{variants} · '
                            f'переездов {result.best[0]} · {result.best[1]:.2f} мм · '
                            f'путь {result.best[2]:.2f} мм · {result.seconds:.2f} с'
                            + (' · лимит времени' if result.stopped else ''))

        self.run('Варианты / длинные переезды',lambda stop, report: optimize(points,variants,seconds,stop,report,previous),
                 apply)

    def route_targets(self, project):
        groups = project.get('fill_groups', [])
        selected = self.selected_groups('filled')
        if selected:
            targets = [i for i in sorted(selected) if groups[i]['centers']]
            if not targets:
                raise ValueError('В выделенных группах заполнения нет центров.')
            return targets
        targets = [i for i, group in enumerate(groups) if group['centers']]
        if project['centers']:
            if not targets:
                return []
            choice = self.choose('Для каких центров рассчитать маршрут',
                                 ['Обычные центры', 'Все группы заполнения'])
            if choice is None:
                return None
            return targets if choice == 1 else []
        if targets:
            return targets
        raise ValueError('Добавьте обычные центры или группы заполнения области.')

    def route_fill_groups(self, project, targets, settings=None):
        groups = project['fill_groups']

        def compute(stop, report):
            records = []
            for index in targets:
                group = groups[index]
                report(f'Заполнение {index+1}', group['name'])
                if settings is None:
                    record = studio.simple_route(group['centers'], stop)
                else:
                    previous = group.get('route')
                    if previous and previous.get('method') != 'simple':
                        previous = SearchResult(**previous)
                    else:
                        previous = None
                    result = optimize(group['centers'], *settings, cancel=stop, previous=previous)
                    if result.cancelled:
                        return None
                    record = asdict(result)
                    record.update(route=[list(point) for point in result.route],
                                  best=list(result.best), baseline=list(result.baseline))
                records.append(record)
            return records

        def apply(records):
            if records is None or self.project != project:
                return
            for index, record in zip(targets, records):
                groups[index]['route'] = record
            if settings is not None:
                project['search'] = list(settings)
            self.commit(project, keep=True)
            self.status.set(f'Маршрут сохранён для групп заполнения: {len(records)}.')

        self.run('Маршруты заполнения', compute, apply)

    def reverse(self):
        p = self.snapshot()
        studio.current_route(p)
        p['route']['route'].reverse()
        p['route']['best'] = list(score(p['route']['route']))
        self.commit(p,keep=True)

    def origin_exact(self,relative):
        p = self.snapshot()
        first = studio.current_route(p)[0] if relative else (0,0)
        x,y = p['origin']
        values = self.ask('Ноль программы',[('X, мм (+ вправо)',x-first[0]),('Y, мм (+ вверх)',y-first[1])])
        if values:
            x,y = map(float,values)
            q = [x+first[0],y+first[1]]
            if not curves.coordinate(q):
                raise ValueError('Координаты должны быть конечными.')
            p['origin'] = q
            self.commit(p,keep=True)

    def export(self):
        p = self.snapshot()
        group, manual, fill_group = None, False, None
        labels = self.group_labels(p)
        choices = list(range(len(labels)))
        for i, item in enumerate(p.get('fill_groups', [])):
            if item['centers']:
                order = ' · сохранённый маршрут' if item.get('route') else ''
                labels.append(f'Заполнение {i+1} · {item["name"]} · {len(item["centers"])} проколов{order}')
                choices.append(('fill',i))
        editable = workflow.paths(p)
        if labels or editable:
            if p['centers']:
                labels.insert(0, f'Обычные центры · {len(p["centers"])} проколов')
                choices.insert(0, None)
            if editable and p.get('manual_paths'):
                labels.append('Ручной порядок · все редактируемые пути')
                choices.append('manual')
            if not choices:
                raise ValueError('Включите «Ручной порядок путей» на панели последовательности.')
            selected = self.choose('Что экспортировать в DST', labels, 'Выберите набор или ручную последовательность.')
            if selected is None:
                return
            chosen = choices[selected]
            manual = chosen == 'manual'
            if isinstance(chosen,tuple):
                fill_group = chosen[1]
            elif not manual:
                group = chosen
        if fill_group is not None:
            count = len(p['fill_groups'][fill_group]['centers'])
        elif manual:
            count = sum(len(item['punch']['centers']) for _, item in editable)
        elif group is not None:
            count = len(p['contour_groups'][group]['centers'])
        else:
            count = len(studio.current_route(p))
            if not p['verified']:
                raise ValueError('Проверьте центры для текущей области.')
        path = filedialog.asksaveasfilename(parent=self.root,filetypes=[('Tajima DST','*.dst')],defaultextension='.dst',
                                            confirmoverwrite=True)
        if path:
            def apply(data):
                studio.atomic(path,data)
                self.status.set(f'DST записан · {count} проколов · {path}')
            self.run('Подготовка DST',lambda stop, report: studio.export_data(p,Path(path).stem,stop,report,group=group,manual=manual,fill_group=fill_group),apply)

    def export_dxf(self):
        p = self.snapshot()
        item = p['paths'][self.one_object()]
        if 'punch' in item or not item['curve']['closed']:
            raise ValueError('Для экспорта DXF выберите обычный замкнутый контур.')
        curve = item['curve']
        path = filedialog.asksaveasfilename(parent=self.root,filetypes=[('AutoCAD DXF','*.dxf')],
                                            defaultextension='.dxf',confirmoverwrite=True)
        if path:
            def apply(data):
                studio.atomic(path,data)
                self.status.set(f'Исходный контур записан в DXF · {path}')
            self.run('Подготовка DXF', lambda stop, report: contour_output.dxf_data(curve, stop), apply)


def main():
    frozen_tk.configure()
    root = tk.Tk()
    app = Studio(root)
    if len(sys.argv) == 3 and sys.argv[1] == '--verify-selection-workflow':
        from selection_fill_exe_check import run
        root.update()
        try:
            return run(app,sys.argv[2])
        finally:
            root.destroy()
    if '--smoke-test' in sys.argv:
        if len(sys.argv) == 3:
            path = sys.argv[2]
            project = studio.load(path)
            if project['route']:
                studio.current_route(project)
            app.replace(project,path)
        root.after(250,root.destroy)
    elif len(sys.argv) == 2:
        path = sys.argv[1]
        root.after_idle(app.safe(lambda: app.replace(studio.load(path),path)))
    root.mainloop()


if __name__ == '__main__':
    sys.exit(main())
