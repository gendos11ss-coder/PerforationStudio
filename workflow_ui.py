# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Workflow commands shared by the canvas and path sequence panel."""
from copy import deepcopy
import math
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from uuid import uuid4

from PIL import Image, ImageTk
from curve_geometry import lerp

import curve_path as curves
import scan_background
import selection_fill
import studio
import workflow_geometry as workflow


class WorkflowCommands:
    def workflow_panel(self, parent):
        panel = ttk.Frame(parent, padding=(5, 6))
        panel.pack(side='left', fill='y')
        for label, mode in [('Стрелка', 'Объекты'), ('Точки', 'Узлы'), ('Обводка', 'Обводка')]:
            ttk.Radiobutton(panel, text=label, value=mode, variable=self.mode, style='Toolbutton',
                            command=self.mode_changed).pack(fill='x', pady=2)
        tools = ttk.Menubutton(panel, text='Другие режимы')
        tools.pack(fill='x', pady=(8, 2))
        menu = tk.Menu(tools, tearoff=False)
        tools['menu'] = menu
        for mode in ('Участки', 'Центры', '+ Центр', 'Перенос', 'Поворот', 'Центр вращения', 'Ноль'):
            menu.add_radiobutton(label=mode, value=mode, variable=self.mode, command=self.mode_changed)
        ttk.Separator(panel).pack(fill='x', pady=8)
        ttk.Button(panel, text='Закончить линию', command=self.safe(self.finish_open)).pack(fill='x')
        ttk.Button(panel, text='Замкнуть контур', command=self.safe(self.finish_trace)).pack(fill='x', pady=2)
        ttk.Button(panel, text='Пути проколов', command=self.toggle_sequence).pack(fill='x', pady=8)

    def toggle_sequence(self):
        if self.sequence_frame.winfo_manager():
            self.sequence_frame.pack_forget()
        else:
            self.sequence_frame.pack(side='right', fill='y', before=self.canvas)
            self.sync_sequence()

    def setup_sequence(self, parent):
        self.sequence_frame = panel = ttk.Frame(parent, padding=5)
        ttk.Label(panel, text='Пути и группы проколов').pack(anchor='w')
        self.manual_var = tk.BooleanVar()
        ttk.Checkbutton(panel, text='Ручной порядок путей', variable=self.manual_var,
                        command=self.safe(self.change_manual)).pack(anchor='w', pady=(4, 5))
        self.sequence = tk.Listbox(panel, width=29, height=10, exportselection=False, selectmode='extended')
        self.sequence.pack(fill='both', expand=True)
        self.sequence.bind('<<ListboxSelect>>', self.safe(self.select_sequence))
        self.sequence.bind('<Delete>', self.safe(self.delete))
        self.sequence.bind('<Control-KeyPress>', self.safe(self.history_key))
        controls = ttk.Frame(panel)
        controls.pack(fill='x')
        for label, command in [('↑', lambda: self.reorder(-1)), ('↓', lambda: self.reorder(1)),
                               ('Направление', self.reverse_path)]:
            ttk.Button(controls, text=label, width=3 if len(label) == 1 else 12,
                       command=self.safe(command)).pack(side='left')
        ttk.Button(panel, text='Шаг и начало…', command=self.safe(self.edit_punch)).pack(fill='x', pady=3)
        ttk.Button(panel, text='Создать из выбранной линии…',
                   command=self.safe(self.make_punch)).pack(fill='x')
        ttk.Button(panel, text='Создать путь по порядку центров…',
                   command=self.safe(self.convert_legacy)).pack(fill='x', pady=(3,0))
        self.sequence_key = None

    def change_manual(self):
        p = self.snapshot()
        p['manual_paths'] = self.manual_var.get()
        self.commit(p, keep=True)

    def object_indices(self):
        return {key[1] for key in self.selected if key[0] in ('object', 'node', 'segment', 'handle')}

    def one_object(self):
        indexes = self.object_indices()
        if len(indexes) != 1:
            raise ValueError('Выберите один объект на холсте.')
        return next(iter(indexes))

    def select_object(self, index):
        self.selected = {('object', index)}
        self.draw()
        self.describe_selection()

    def sequence_entries(self):
        rows = []
        for n,(i,item) in enumerate(workflow.paths(self.project),1):
            options = item['punch']
            title = item.get('name',f'Путь {n}')
            direction = '←' if options['reverse'] else '→'
            rows.append((('object',i),f'{title} · {len(options["centers"])} · {direction}'))
        for i,g in enumerate(self.project.get('contour_groups', [])):
            rows.append((('legacy',i),f'По контуру {i+1} · {len(g["centers"])} · без пути'))
        for i,g in enumerate(self.project.get('fill_groups', [])):
            order = ' · маршрут сохранён' if g.get('route') else ''
            rows.append((('filled',i),f'Заполнение {i+1} · {g["name"]} · {len(g["centers"])}{order}'))
        for i,item in enumerate(self.project['paths']):
            if 'punch' not in item:
                rows.append((('object',i),f'{selection_fill.name(i)} · геометрия'))
        return rows

    def sync_sequence(self):
        entries = self.sequence_entries()
        self.manual_var.set(bool(self.project.get('manual_paths')))
        key = tuple(entries)
        if key != self.sequence_key:
            self.sequence_key = key
            self.sequence.delete(0, 'end')
            for _,label in entries:
                self.sequence.insert('end',label)
        selected = self.object_indices()
        current = tuple(n for n, (key,_) in enumerate(entries)
                        if key in self.selected or key[0] == 'object' and key[1] in selected)
        if tuple(self.sequence.curselection()) != current:
            self.sequence.selection_clear(0, 'end')
            for n in current:
                self.sequence.selection_set(n)
            if current:
                self.sequence.see(current[0])

    def select_sequence(self, event=None):
        selection = self.sequence.curselection()
        if selection:
            entries = self.sequence_entries()
            keys = [entries[row][0] for row in selection]
            kind,i = keys[0]
            if all(key[0] == 'filled' for key in keys):
                self.selected = set(keys)
                self.draw()
                self.describe_selection()
                return
            self.selected = {(kind,i)}
            if kind == 'object':
                self.mode.set('Узлы' if 'punch' in self.project['paths'][i] else 'Объекты')
                self.mode_changed()
            else:
                self.draw()
            self.describe_selection()

    def convert_legacy(self):
        p = self.snapshot()
        selected = self.selected_groups('legacy')
        if len(selected) != 1:
            raise ValueError('Выберите в списке одну старую группу «По контуру» без пути.')
        index = next(iter(selected))
        old = p['contour_groups'][index]
        points = old['centers']
        if len(points) < 2 or len(set(map(tuple,points))) != len(points):
            raise ValueError('Для пути нужны как минимум два различных центра без совпадений.')
        curve = studio.polyline(points,closed=len(points) >= 3)
        options = self.punch_dialog(curve,workflow.parameters(old['requested_step'],old['mode']))
        if options is None:
            return
        item = studio.obj(curve)
        item['name'] = f'Путь из группы {index+1}'
        item['punch'] = dict(options,id=uuid4().hex)
        p['contour_groups'].pop(index)
        p['paths'].append(item)
        p.setdefault('manual_paths', True)
        workflow.update(p,self.project,studio.LIMIT)
        self.preview = p
        try:
            self.draw()
            choice = self.choose('Предпросмотр пути по центрам', [],
                                 f'Точки соединены в сохранённом порядке. '
                                 f'Проколов в старой группе: {len(points)}, после пересчёта: {len(item["punch"]["centers"])}.',
                                 ('Заменить группу путём', 'Отмена'))
        finally:
            self.preview = None
            self.draw()
        if choice == 0:
            self.selected = {('object',len(p['paths'])-1)}
            self.mode.set('Узлы')
            self.commit(p,keep=True)
            self.mode_changed()

    def fill(self):
        self.fill_selected()

    def fill_with_exclusions(self):
        if not self.object_indices():
            raise ValueError('Сначала выделите контуры для заполнения.')
        self.ready()
        targets = self.object_indices()
        choices = [i for i,item in enumerate(self.project['paths'])
                   if i not in targets and item['curve']['closed'] and 'punch' not in item]
        if not choices:
            raise ValueError('Нет других замкнутых контуров. Снимите выделение с будущих исключений.')
        dialog = tk.Toplevel(self.root)
        dialog.title('Исключить из заполнения')
        dialog.transient(self.root)
        ttk.Label(dialog,text='Выберите контуры, которые нужно вычесть.').pack(padx=10,pady=6)
        items = tk.Listbox(dialog,selectmode='extended',exportselection=False,width=34)
        for i in choices:
            items.insert('end',selection_fill.name(i))
        items.pack(padx=10,fill='both',expand=True)
        picked = []

        def accept():
            picked.extend(choices[i] for i in items.curselection())
            dialog.destroy()

        ttk.Button(dialog,text='Продолжить',command=accept).pack(pady=5)
        ttk.Button(dialog,text='Отмена',command=dialog.destroy).pack(pady=5)
        dialog.bind('<Escape>',lambda e: dialog.destroy())
        dialog.grab_set()
        items.focus_set()
        self.root.wait_window(dialog)
        if picked:
            self.fill_selected(picked)

    def draw_fill_outline(self):
        for _,geometry in self.fill_outline:
            polygons = [geometry] if geometry.geom_type == 'Polygon' else geometry.geoms
            for polygon in polygons:
                if polygon.geom_type != 'Polygon':
                    continue
                for ring in [polygon.exterior,*polygon.interiors]:
                    self.line(ring.coords,fill='#26934f',dash=(4,3),width=4,tags='fill-preview')

    def fill_selected(self, exclusions=()):
        p = self.snapshot()
        targets = self.object_indices()
        if not targets:
            raise ValueError('Выделите один или несколько замкнутых контуров в режиме «Стрелка».')
        areas,issues = selection_fill.regions(p,targets,exclusions)
        self.fill_issues = issues
        if issues:
            self.draw()
            message = '\n'.join(f'{selection_fill.name(i)} — {reason}' for i,reason in issues.items())
            self.status.set('Проблемные контуры отмечены на холсте. Выделение сохранено.')
            messagebox.showwarning('Заполнение недоступно',message,parent=self.root)
            return
        old = p['fill_groups'][-1] if p.get('fill_groups') else None
        settings = old['config'] if old else dict(px=5,py=5,sx=0,sy=0,clearance=2,stagger=False,angle=0)
        values = self.ask('Заполнение выделенных контуров', [
            ('Шаг X, мм',settings['px']), ('Шаг Y, мм',settings['py']), ('Смещение X, мм',settings['sx']),
            ('Смещение Y, мм',settings['sy']), ('Отступ центров, мм',settings['clearance']),
            ('Тип сетки (0 — ряды, 1 — шахматная)',int(settings['stagger'])),
            ('Диаметр, мм',old['diameter'] if old else p['diameter']), ('Угол сетки, °',settings['angle'])])
        if values is None:
            return
        settings,diameter = selection_fill.config(values)
        previous = studio.total_centers(p)

        def apply(result):
            groups,overlaps,clashes = result
            count = sum(len(g['centers']) for g in groups)
            p.setdefault('fill_groups', []).extend(groups)
            self.preview, self.fill_outline = p, areas
            lines = [f'{g["name"]} — {len(g["centers"])} проколов' for g in groups]
            lines.extend((f'Новых центров: {count}',f'Итог в проекте: {previous+count} из {studio.LIMIT}'))
            for title,pairs in [('Пересекаются',overlaps),('Совпадающие центры',clashes)]:
                if pairs:
                    lines.append(title + ' — ' + ', '.join(f'{selection_fill.name(a)} / {selection_fill.name(b)}'
                                                         for a,b in pairs))
            try:
                self.draw()
                buttons = (('Уточнить выделение', 'Сохранить совпадения', 'Отмена') if clashes else
                           ('Применить все группы', 'Отмена') if count else ('Уточнить выделение', 'Отмена'))
                choice = self.choose('Предпросмотр заполнения', [], '\n'.join(lines),buttons)
            finally:
                self.preview, self.fill_outline = None, []
                self.draw()
            if count and choice == (1 if clashes else 0):
                self.commit(p,keep=True)
                self.status.set(f'Групп добавлено: {len(groups)} · новых центров: {count} · всего: {previous+count}')
            elif clashes:
                self.fill_issues = {i:'совпадающие центры' for pair in clashes for i in pair}
                self.status.set('Выделение сохранено. Уточните контуры или выберите исключения.')
                self.draw()

        self.run('Заполнение выбранных контуров',
                 lambda stop,report: selection_fill.calculate(
                     areas,settings,diameter,studio.LIMIT-previous,stop,report),apply)

    def reorder(self, direction):
        i = self.one_object()
        p = self.snapshot()
        indices = [index for index, _ in workflow.paths(p)]
        if i not in indices:
            raise ValueError('Выберите путь проколов.')
        n = indices.index(i) + direction
        if 0 <= n < len(indices):
            j = indices[n]
            p['paths'][i], p['paths'][j] = p['paths'][j], p['paths'][i]
            self.selected = {('object', j)}
            self.commit(p, keep=True)

    def punch_dialog(self, curve, options):
        fields = [('Шаг, мм', options['step']), ('0 — равномерно, 1 — точный шаг', int(options['mode'] == 'exact'))]
        if curve['closed']:
            fields.append(('Начальный узел (с 1)', options['start']+1))
        fields.append(('0 — по ходу, 1 — обратно', int(options['reverse'])))
        values = self.ask('Параметры пути проколов', fields)
        if values is None:
            return None
        mode, reverse = int(values[1]), int(values[-1])
        if mode not in (0, 1) or reverse not in (0, 1):
            raise ValueError('Укажите 0 или 1 для режима и направления.')
        start = int(values[2])-1 if curve['closed'] else 0
        return workflow.parameters(float(values[0]), ('uniform', 'exact')[mode], start, bool(reverse),
                                   options.get('omit_end', False))

    def make_punch(self):
        p = self.snapshot()
        i = self.one_object()
        source = p['paths'][i]
        if 'punch' in source:
            return self.edit_punch()
        options = self.punch_dialog(source['curve'], workflow.parameters(.4))
        if options is None:
            return
        item = studio.obj(deepcopy(source['curve']), source['layer'], source['color'])
        item['punch'] = dict(options, id=uuid4().hex)
        p['paths'].append(item)
        p.setdefault('manual_paths', True)
        self.commit(p)
        self.select_object(len(p['paths'])-1)
        if not self.sequence_frame.winfo_manager():
            self.toggle_sequence()

    def edit_punch(self):
        p = self.snapshot()
        item = p['paths'][self.one_object()]
        if 'punch' not in item:
            raise ValueError('Выберите редактируемый путь проколов.')
        old = item['punch']
        options = self.punch_dialog(item['curve'], old)
        if options is not None:
            item['punch'] = dict(options, id=old['id'])
            self.commit(p, keep=True)

    def reverse_path(self):
        p = self.snapshot()
        item = p['paths'][self.one_object()]
        if 'punch' in item:
            item['punch']['reverse'] = not item['punch']['reverse']
        else:
            self.geometry_change(p, self.object_indices())
            item['curve'] = curves.reverse_curve(item['curve'])
            if 'round_nodes' in item['curve']:
                count = len(item['curve']['nodes'])
                item['curve']['round_nodes'] = sorted(count-1-n for n in item['curve']['round_nodes'])
        self.commit(p, keep=True)

    def start_here(self):
        selected = [(i, n) for kind, i, *rest in self.selected if kind == 'node' for n in rest]
        if len(selected) != 1:
            raise ValueError('Выберите один узел пути.')
        i, n = selected[0]
        p = self.snapshot()
        item = p['paths'][i]
        if 'punch' not in item or not item['curve']['closed']:
            raise ValueError('Выберите узел замкнутого пути проколов.')
        item['punch']['start'] = n
        self.commit(p, keep=True)

    def draw_workflow_routes(self, p):
        entries = workflow.paths(p)
        previous = p['origin']
        for order, (i, item) in enumerate(entries, 1):
            points = item['punch'].get('centers')
            if not points:
                continue
            start, end = points[0], points[-1]
            if p.get('manual_paths'):
                self.line([previous, start], arrow='last', dash=(5, 4), fill='#77509c', tags='route')
            previous = end
            if not self.only_travel.get():
                curve = item['curve']
                walk = self.display_points(curve)
                if item['punch']['reverse']:
                    walk = walk[::-1]
                lengths = [math.dist(a,b) for a,b in zip(walk,walk[1:])]
                total = math.fsum(lengths)
                if total*self.scale >= 10:
                    targets = iter((total*.22,total*.52,total*.82))
                    target = next(targets, None)
                    traversed = 0.
                    for a,b,length in zip(walk,walk[1:],lengths):
                        while target is not None and length and target <= traversed+length:
                            t = (target-traversed)/length
                            half = min(.38, 8/(self.scale*length))
                            self.line([lerp(a,b,max(0,t-half)),lerp(a,b,min(1,t+half))],
                                      arrow='last', fill='#007e87', tags='route')
                            target = next(targets,None)
                        if target is None:
                            break
                        traversed += length
                self.marker(start, 5, '#007252', square=True)
                self.marker(end, 3, '#7b3285')
                x, y = self.screen(start)
                self.canvas.create_text(x+9,y-9,text=str(order),anchor='w',fill='#004b58',tags='route')
        if entries and p.get('manual_paths'):
            self.line([previous,p['origin']], arrow='last', dash=(5,4), fill='#77509c', tags='route')

    def trace_motion(self, event):
        if self.mode.get() != 'Обводка' or not self.trace['nodes']:
            return
        self.canvas.delete('trace-preview')
        self.line([self.trace['nodes'][-1], self.world(event.x, event.y)], fill='#a24452',
                  dash=(4,3), tags='trace-preview')

    def finish_open(self, event=None):
        return self.finish_trace(event, closed=False)

    def independent_offset(self):
        p = self.snapshot()
        item = p['paths'][self.one_object()]
        curve = item['curve']
        value = 2.
        while True:
            result = simple_offset_dialog(self.root, curve['closed'], value)
            if result is None:
                return
            value = result
            rings, diagnostics = workflow.offset_shapes(curve, value)
            candidate = deepcopy(p)
            new = [dict(studio.obj(studio.polyline(points, closed), item['layer'], item['color']),
                        derived_offset=True) for points, closed in rings]
            for obj in new:
                try:
                    curves.checked_points(obj['curve'])
                except ValueError as exc:
                    obj['issue'] = str(exc)
                    diagnostics.append(str(exc))
            first = len(p['paths'])
            candidate['paths'].extend(new)
            prior = self.selected
            self.selected = {('object', n) for n in range(first, len(candidate['paths']))}
            self.preview = candidate
            try:
                self.draw()
                choice = self.choose('Предпросмотр отступа', [],
                                     '\n'.join([f'Отдельных контуров и участков: {len(new)}', *dict.fromkeys(diagnostics)]),
                                     ('Применить', 'Изменить расстояние', 'Отмена'))
            finally:
                self.preview = None
                self.selected = prior
                self.draw()
            if choice == 0:
                self.commit(candidate)
                self.select_object(first)
                self.status.set('Отступ добавлен. ' + ' '.join(dict.fromkeys(diagnostics)))
                return
            if choice != 1:
                return

    def open_scan(self):
        self.ready()
        path = filedialog.askopenfilename(parent=self.root,
                                          filetypes=[('Изображения', '*.png *.jpg *.jpeg *.tif *.tiff *.bmp'),
                                                     ('Все файлы', '*.*')])
        if path:
            self.run('Чтение скана', lambda stop, report: scan_background.read(path), self.apply_scan)

    def from_scanner(self):
        self.run('WIA · сканирование', lambda stop, report: scan_background.acquire(), self.apply_scan)

    def apply_scan(self, record):
        if record is None:
            self.status.set('Сканирование отменено.')
            return
        if record['dpi'] is None:
            values = self.ask('Укажите фактическое разрешение сканирования', [('DPI по X', ''), ('DPI по Y', '')])
            if not values:
                return
            record['dpi'] = list(map(float, values))
            if not scan_background.valid_dpi(record['dpi']):
                raise ValueError('Укажите разрешение от 20 до 9 600 DPI по каждой оси.')
        p = self.snapshot()
        p['scan'] = record
        self.commit(p, keep=True)
        self.fit()

    def scan_settings(self):
        p = self.snapshot()
        scan = p.get('scan')
        if not scan:
            raise ValueError('Сначала откройте скан.')
        values = self.ask('Положение и прозрачность подложки', [('X левого верхнего угла, мм', scan['anchor'][0]),
                            ('Y левого верхнего угла, мм', scan['anchor'][1]),
                            ('Непрозрачность, %', round(100*scan['opacity']))])
        if values:
            x,y,a = map(float, values)
            if not curves.coordinate((x,y)) or not 0 <= a <= 100:
                raise ValueError('Проверьте координаты и непрозрачность от 0 до 100%.')
            scan.update(anchor=[x,y], opacity=a/100)
            self.commit(p, keep=True)

    def toggle_scan(self):
        p = self.snapshot()
        if not p.get('scan'):
            raise ValueError('Сначала откройте скан.')
        p['scan']['visible'] = not p['scan']['visible']
        self.commit(p, keep=True)

    def remove_scan(self):
        p = self.snapshot()
        p.pop('scan', None)
        self.commit(p, keep=True)

    def draw_scan(self, project):
        scan = project.get('scan')
        if not scan:
            self.scan_source = self.scan_image = self.scan_photo = self.scan_view = None
            return
        if not scan['visible'] or scan['opacity'] == 0:
            return
        if self.scan_source is not scan['png']:
            self.scan_source = scan['png']
            self.scan_image = scan_background.decode(scan)
            self.scan_view = None
        x1,y1,x2,y2 = scan_background.extent(scan)
        left, top = self.screen((x1,y2))
        right, bottom = self.screen((x2,y1))
        x = max(-96, math.floor(left))
        y = max(-96, math.floor(top))
        endx = min(self.canvas.winfo_width()+96, math.ceil(right))
        endy = min(self.canvas.winfo_height()+96, math.ceil(bottom))
        if endx <= x or endy <= y:
            return
        key = (left,top,right,bottom,x,y,endx,endy,scan['opacity'])
        if key != self.scan_view:
            w,h = self.scan_image.size
            factors = w/(right-left), h/(bottom-top)
            region = ((x-left)*factors[0], (y-top)*factors[1],
                      (endx-left)*factors[0], (endy-top)*factors[1])
            image = self.scan_image.transform((endx-x, endy-y), Image.Transform.EXTENT,
                                              region, resample=Image.Resampling.BILINEAR)
            image.putalpha(image.getchannel('A').point([round(i*scan['opacity']) for i in range(256)]))
            self.scan_photo = ImageTk.PhotoImage(image, master=self.canvas)
            self.scan_view = key
        handle = self.canvas.create_image(x,y,image=self.scan_photo,anchor='nw',tags='scan')
        self.canvas.tag_lower(handle)


def simple_offset_dialog(root, closed, value):
    from tkinter import simpledialog
    hint = ('Положительное значение наружу, отрицательное внутрь, мм' if closed
            else 'Расстояние от линии до каждой стороны, мм')
    return simpledialog.askfloat('Отступ выбранной линии', hint, initialvalue=value, parent=root)
