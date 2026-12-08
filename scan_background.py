# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Portable scan backgrounds, calibrated in millimetres using scanner DPI."""
from base64 import b64decode, b64encode
from io import BytesIO
import math
import os
from pathlib import Path
import subprocess
import tempfile

from PIL import Image, ImageOps

MAX_PIXELS = 40_000_000


def valid_dpi(dpi):
    return isinstance(dpi, (list, tuple)) and len(dpi) == 2 and all(
        type(d) in (float, int) and math.isfinite(d) and 20 <= d <= 9600 for d in dpi)


def read(path):
    try:
        with Image.open(path) as source:
            if source.width * source.height > MAX_PIXELS:
                raise ValueError('Скан превышает 40 миллионов пикселей.')
            raw_dpi = source.info.get('dpi')
            dpi = None
            if isinstance(raw_dpi, (tuple, list)) and len(raw_dpi) == 2:
                try:
                    dpi = tuple(float(value) for value in raw_dpi)
                except (TypeError, ValueError, ZeroDivisionError, OverflowError):
                    pass
            orientation = source.getexif().get(274)
            if valid_dpi(dpi) and orientation in (5, 6, 7, 8):
                dpi = dpi[::-1]
            image = ImageOps.exif_transpose(source).convert('RGBA')
    except Image.DecompressionBombError as exc:
        raise ValueError('Скан слишком велик.') from exc
    payload = BytesIO()
    image.save(payload, format='PNG', compress_level=3)
    return dict(png=b64encode(payload.getvalue()).decode('ascii'), size=list(image.size),
                dpi=list(dpi) if valid_dpi(dpi) else None, anchor=[0, 0],
                opacity=.55, visible=True)


def decode(record):
    with Image.open(BytesIO(b64decode(record['png'], validate=True)), formats=['PNG']) as source:
        if source.width * source.height > MAX_PIXELS or list(source.size) != record['size']:
            raise ValueError('Размер встроенной подложки не совпадает с проектом.')
        return source.convert('RGBA')


def extent(record):
    x, y = record['anchor']
    w, h = (25.4 * p / dpi for p, dpi in zip(record['size'], record['dpi']))
    return x, y-h, x+w, y


def acquire():
    exe = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    with tempfile.TemporaryDirectory(prefix='perforation-wia-') as folder:
        output = Path(folder) / 'scan.tif'
        script = """
        $ErrorActionPreference = 'Stop'
        $dialog = New-Object -ComObject WIA.CommonDialog
        $image = $dialog.ShowAcquireImage(1, 0, 0, '{B96B3CB1-0728-11D3-9D7B-0000F81EF32E}', $false, $true, $false)
        if ($image) { $image.SaveFile($env:PERFORATION_SCAN_FILE) }
        """
        run = subprocess.run([str(exe), '-NoProfile', '-STA', '-Command', script],
                             env=dict(os.environ, PERFORATION_SCAN_FILE=str(output)),
                             capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        if run.returncode:
            raise ValueError('WIA не получила изображение. Проверьте доступность сканера в Windows или откройте файл скана.')
        return read(output) if output.exists() else None
