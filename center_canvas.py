# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Viewport raster and world-coordinate hit testing for perforation centers."""
import math

import numpy as np
from PIL import Image, ImageDraw, ImageTk

PAD = 96


class CenterIndex:
    def __init__(self):
        self.source = None

    def load(self, points):
        if self.source is not points:
            self.source = points
            coords = np.asarray(points, dtype=float).reshape(-1, 2)
            self.order = np.argsort(coords[:, 0], kind='stable')
            self.sorted_coords = coords[self.order]

    def box(self, points, left, bottom, right, top):
        self.load(points)
        xs = self.sorted_coords[:, 0]
        start = xs.searchsorted(left)
        end = xs.searchsorted(right, side='right')
        ys = self.sorted_coords[start:end, 1]
        return self.order[start:end][(ys >= bottom) & (ys <= top)]

    def nearest(self, points, point, radius):
        x,y = point
        candidates = self.box(points, x-radius,y-radius,x+radius,y+radius)
        if not len(candidates):
            return None
        distance,index = min((math.dist(point,points[i]),int(i)) for i in candidates)
        return index if distance < radius else None


def marker_radius(diameter, scale):
    return max(1., diameter*scale/2)


class PathCenterIndex:
    """Keep the owner of every generated center, independent of the canvas raster."""

    def __init__(self):
        self.references = ()
        self.points = []
        self.owners = []
        self.index = CenterIndex()

    def hits(self, paths, point, radius):
        refs = tuple((i, item['punch']['centers']) for i, item in enumerate(paths) if 'punch' in item)
        return self.group_hits(refs, point, radius)

    def group_hits(self, refs, point, radius):
        if len(refs) != len(self.references) or any(
                i != j or a is not b for (i,a),(j,b) in zip(refs,self.references)):
            self.references = refs
            self.points = [p for _, centers in refs for p in centers]
            self.owners = [i for i, centers in refs for _ in centers]
        if not self.points:
            return {}
        x,y = point
        nearby = self.index.box(self.points,x-radius,y-radius,x+radius,y+radius)
        result = {}
        for j in nearby:
            distance = math.dist(point,self.points[j])
            if distance <= radius:
                owner = self.owners[j]
                result[owner] = min(distance,result.get(owner,math.inf))
        return result


class Ink:
    def __init__(self, canvas):
        self.canvas = canvas
        self.item = canvas.create_image(-PAD,-PAD,anchor='nw',state='hidden',tags=('center-raster','detail'))
        self.photo = None
        self.key = None
        self.origin = (0,0)

    def draw(self, key, size, layers, view, radius, shift=(0.,0.)):
        if key != self.key:
            width,height = size
            scale,x0,y0 = view
            visible_layers = []
            for points, color, *override in layers:
                layer_radius = override[0] if override else radius
                if not len(points):
                    continue
                x = points[:,0]*scale + x0 + shift[0]
                y = y0 - points[:,1]*scale + shift[1]
                # Include centers just outside the viewport when their outlines are visible.
                visible = ((x >= -PAD-layer_radius) & (x <= width+PAD+layer_radius) &
                           (y >= -PAD-layer_radius) & (y <= height+PAD+layer_radius))
                if layer_radius > min(width,height):
                    far_x = np.maximum(abs(x+PAD),abs(x-width-PAD))
                    far_y = np.maximum(abs(y+PAD),abs(y-height-PAD))
                    visible &= far_x*far_x + far_y*far_y >= (layer_radius-1)**2
                if visible.any():
                    visible_layers.append((x[visible],y[visible],color,layer_radius))
            self.key = key
            if not visible_layers:
                if self.photo is not None:
                    self.canvas.itemconfigure(self.item,image='',state='hidden')
                    self.photo = None
                return
            left = max(-PAD, math.floor(min(x.min()-r for x,_,_,r in visible_layers)))
            top = max(-PAD, math.floor(min(y.min()-r for _,y,_,r in visible_layers)))
            right = min(width+PAD, math.ceil(max(x.max()+r for x,_,_,r in visible_layers))+1)
            bottom = min(height+PAD, math.ceil(max(y.max()+r for _,y,_,r in visible_layers))+1)
            # A continuous alpha region avoids thousands of tiny Win32 regions
            # in Tk's photo uploader. Alpha 1 leaves the white canvas unchanged.
            image = Image.new('RGBA',(max(1,right-left),max(1,bottom-top)),(255,255,255,1))
            draw = ImageDraw.Draw(image)
            for x,y,color,radius in visible_layers:
                for a,b in zip(x,y):
                    draw.ellipse((math.floor(a-radius+.5)-left,math.floor(b-radius+.5)-top,
                                  math.floor(a+radius+.5)-left,math.floor(b+radius+.5)-top),outline=color)
            photo = ImageTk.PhotoImage(image,master=self.canvas)
            self.canvas.itemconfigure(self.item,image=photo,state='normal')
            self.photo,self.origin = photo,(left,top)
        self.move(0,0)

    def move(self,x,y):
        self.canvas.coords(self.item,self.origin[0]+x,self.origin[1]+y)


class CenterCanvas:
    def __init__(self, canvas):
        self.canvas = canvas
        self.base = Ink(canvas)
        self.highlight = Ink(canvas)
        self.references = ()
        self.owners = ()
        self.revision = 0
        self.view = None
        self.anchor = (0.,0.)

    def draw(self, project, indices, view, shift=None, *, picked=(), picked_groups=()):
        legacy = tuple(g['centers'] for g in project.get('contour_groups', []))
        paths = tuple((i,item['punch']['centers']) for i,item in enumerate(project.get('paths', [])) if 'punch' in item)
        fills = project.get('fill_groups', [])
        contour_refs = (*legacy, *(centers for _,centers in paths))
        refs = (project['centers'], *contour_refs, *(group['centers'] for group in fills))
        owners = (len(legacy), tuple(i for i,_ in paths), tuple(g['diameter'] for g in fills))
        if (len(refs) != len(self.references) or any(a is not b for a,b in zip(refs,self.references))
                or owners != self.owners):
            self.references = refs
            self.owners = owners
            self.centers = np.asarray(refs[0],dtype=float).reshape(-1,2)
            self.groups = np.asarray([p for group in contour_refs for p in group],dtype=float).reshape(-1,2)
            self.fills = [np.asarray(group['centers'],dtype=float).reshape(-1,2) for group in fills]
            self.group_owners = np.asarray([-i-1 for i,group in enumerate(legacy) for _ in group] +
                                           [i for i,centers in paths for _ in centers],dtype=int)
            self.revision += 1
        size = self.canvas.winfo_width(),self.canvas.winfo_height()
        radius = marker_radius(project['diameter'],view[0])
        self.view = view,size
        common = self.revision,view,size,radius
        indices = tuple(sorted(i for i in indices if 0 <= i < len(self.centers)))
        excluded = indices if shift is not None else ()
        points = self.centers
        if excluded:
            mask = np.ones(len(points),dtype=bool)
            mask[list(excluded)] = False
            points = points[mask]
        picked = tuple(sorted(i for i,_ in paths if i in picked))
        layers = [(points,'#282828'),(self.groups,'#006196')]
        active_kind = dict(picked_groups)
        highlighted = (*picked, *(-i-1 for i in active_kind.get('legacy', ())))
        if highlighted:
            mask = np.isin(self.group_owners,highlighted)
            layers[1:] = [(self.groups[~mask],'#006196'),(self.groups[mask],'#c00020')]
        fill_key = self.revision, active_kind.get('filled', ())
        if fill_key != getattr(self,'fill_key',None):
            self.fill_key = fill_key
            grouped = {}
            for i,(group, coords) in enumerate(zip(fills,self.fills)):
                color = '#c00020' if i in fill_key[1] else '#326935'
                grouped.setdefault((color,group['diameter']),[]).append(coords)
            self.fill_layers = [(np.concatenate(items) if len(items) > 1 else items[0],color,diameter)
                                for (color,diameter), items in grouped.items()]
        layers.extend((coords,color,marker_radius(diameter,view[0])) for coords,color,diameter in self.fill_layers)
        self.base.draw((common,excluded,picked,picked_groups),size,layers,view,radius)
        self.anchor = shift or (0.,0.)
        self.highlight.draw((common,indices,self.anchor),size,
                            ((self.centers[list(indices)],'#c00020'),),view,radius,self.anchor)
        self.canvas.tag_raise('center-raster')

    def move_selection(self, view, shift):
        if self.view != (view,(self.canvas.winfo_width(),self.canvas.winfo_height())):
            return False
        x,y = shift[0]-self.anchor[0],shift[1]-self.anchor[1]
        if max(abs(x),abs(y)) > PAD/2:
            return False
        self.highlight.move(x,y)
        return True
