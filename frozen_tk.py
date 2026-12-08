# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
"""Configure Tcl/Tk paths for the Windows executable after PyInstaller's hook."""

import os
import sys
from pathlib import Path


def configure():
    if sys.platform != 'win32' or not getattr(sys, 'frozen', False):
        return
    bundle = Path(sys._MEIPASS)
    for variable, directory in (('TCL_LIBRARY', '_tcl_data'), ('TK_LIBRARY', '_tk_data')):
        path = str(bundle / directory)
        if not path.startswith('\\\\?\\'):
            path = '\\\\?\\UNC\\' + path[2:] if path.startswith('\\\\') else '\\\\?\\' + path
        os.environ[variable] = path
