"""common/library"""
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
from . import state


def _mtlx_bundled_library_dir():
    """The 'libraries' folder inside the add-on package ('' when unknown)."""
    package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    bundled = os.path.join(package_root, "libraries")
    return bundled if os.path.isdir(bundled) else ""


def _mtlx_blender_library_dir():
    """Blender's own MaterialX 'libraries' folder, e.g.
    C:/Program Files/Blender Foundation/Blender 5.3/blender.shared/materialx/libraries
    ('' when it cannot be found)."""
    candidates = []
    try:
        exe_dir = os.path.dirname(os.path.abspath(bpy.app.binary_path))
    except (AttributeError, TypeError, ValueError):
        exe_dir = ""
    if exe_dir:
        version = "%d.%d" % tuple(bpy.app.version[:2])
        candidates += [
            os.path.join(exe_dir, "blender.shared", "materialx", "libraries"),
            os.path.join(exe_dir, "materialx", "libraries"),
            os.path.join(exe_dir, version, "datafiles", "materialx", "libraries"),
            os.path.join(exe_dir, "..", "Resources", version, "datafiles",
                         "materialx", "libraries"),
        ]
    try:
        data_dir = bpy.utils.system_resource('DATAFILES')
        if data_dir:
            candidates.append(os.path.join(data_dir, "materialx", "libraries"))
    except (AttributeError, RuntimeError, ValueError, TypeError):
        pass
    found = [os.path.abspath(path) for path in candidates if os.path.isdir(path)]
    for path in found:
        if os.path.isdir(os.path.join(path, "stdlib")):
            return path
    return found[0] if found else ""


def _mtlx_resolve_library_setting(source, custom_path):
    """Library setting string for a source: ADDON / BLENDER / CUSTOM.
    An empty result makes the scan fall back to the add-on's bundled folder."""
    if source == 'BLENDER':
        return _mtlx_blender_library_dir()
    if source == 'ADDON':
        return ""
    return custom_path or ""


def _mtlx_library_setting(settings):
    return _mtlx_resolve_library_setting(
        getattr(settings, "mtlx_library_source", 'ADDON'),
        getattr(settings, "mtlx_library_paths", ""))


_MTLX_LIBRARY_SOURCE_ITEMS = [
    ('ADDON', "Add-on (bundled)",
     "The MaterialX libraries bundled inside this add-on"),
    ('BLENDER', "Blender's MaterialX",
     "The MaterialX libraries shipped with this Blender "
     "(<Blender folder>/blender.shared/materialx/libraries). Falls back to "
     "the add-on's libraries when that folder is not found"),
    ('CUSTOM', "Custom folder",
     "A MaterialX libraries folder of your choice"),
]


# Library folder settings: an empty string means "use the bundled libraries".
_MTLX_DEFAULT_LIBRARY_PATHS = ""


def _mtlx_library_scan_roots(path_string):
    """Library folders to scan: the user-set folder(s), or the bundled
    'libraries' folder of the add-on when nothing valid is set."""
    roots = set()
    for raw_path in (path_string or "").split(os.pathsep):
        path = bpy.path.abspath(raw_path.strip().strip('"'))
        if path and os.path.isdir(path):
            roots.add(os.path.abspath(path))
            parent = os.path.dirname(os.path.abspath(path))
            if os.path.isdir(os.path.join(parent, "stdlib")):
                roots.add(parent)  # a sub folder of a libraries root
    if not roots:
        bundled = _mtlx_bundled_library_dir()
        if bundled:
            roots.add(os.path.abspath(bundled))
    return sorted(roots)


def current_library_setting():
    """Library setting string from the scene settings, the add-on defaults, or Blender's own folder."""
    settings = None
    try:
        settings = bpy.context.scene.usdbake
    except (AttributeError, RuntimeError):
        settings = None
    if settings is not None:
        return _mtlx_library_setting(settings)
    try:
        prefs = bpy.context.preferences.addons[state._MTLX_ADDON_ID].preferences
        return _mtlx_resolve_library_setting(
            prefs.default_library_source, prefs.default_library_paths)
    except (KeyError, AttributeError, RuntimeError):
        return _mtlx_resolve_library_setting('ADDON', _MTLX_DEFAULT_LIBRARY_PATHS)


def current_library_roots():
    return _mtlx_library_scan_roots(current_library_setting())
