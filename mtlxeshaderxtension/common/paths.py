"""common/paths"""
import bpy
import os
import sys
import tempfile
import glob
import json
import hashlib
import math
import re
import shutil
import subprocess
import time
import uuid
from .state import _MTLX_ADDON_ID


def _mtlx_temp_dir(settings=None):
    """Folder for workers, logs, request/result json, .mtlx and raw bakes.

    Always '<Blender temp>/mtlx_temp'; nothing is ever written next to the
    .blend or into the add-on / user config folders.
    """
    base = bpy.app.tempdir or tempfile.gettempdir()
    path = os.path.abspath(os.path.join(base, "mtlx_temp"))
    os.makedirs(path, exist_ok=True)
    return path


def find_python():
    exe = sys.executable
    if exe and "blender" not in os.path.basename(exe).lower():
        return exe
    pats = [os.path.join(sys.prefix, "bin", "python*"), os.path.join(sys.prefix, "python*")]
    for pat in pats:
        for c in sorted(glob.glob(pat)):
            if os.path.isfile(c) and not c.endswith((".dll", ".lib", ".txt")):
                return c
    return exe


def last_line(path):
    try:
        with open(path, "r", errors="replace") as f:
            lines = [l.strip() for l in f.read().splitlines() if l.strip()]
        return lines[-1][:120] if lines else ""
    except OSError:
        return ""


def _mtlx_path_is_within(path, root):
    try:
        return os.path.commonpath((
            os.path.normcase(os.path.realpath(path)),
            os.path.normcase(os.path.realpath(root)),
        )) == os.path.normcase(os.path.realpath(root))
    except (OSError, ValueError):
        return False


def _mtlx_texture_dir(settings=None):
    """Folder next to the .blend for kept bakes ('' = not available)."""
    if not bpy.data.filepath:
        return ""
    path = os.path.join(os.path.dirname(bpy.path.abspath(bpy.data.filepath)),
                        "mtlxtextures")
    os.makedirs(path, exist_ok=True)
    return path


def _mtlx_viewport_resolution(settings):
    factor = {'1X': 1, '2X': 2, '4X': 4, '8X': 8, '16X': 16}.get(
        getattr(settings, "viewport_downgrade", '1X'), 1)
    return max(64, int(settings.res) // factor)


def _mtlx_prefs():
    try:
        return bpy.context.preferences.addons[_MTLX_ADDON_ID].preferences
    except (KeyError, AttributeError):
        return None
