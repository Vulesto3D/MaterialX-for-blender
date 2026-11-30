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


def _mtlx_excluded_library_dirs():
    excluded = set()
    for getter in (_mtlx_blender_library_dir, _mtlx_bundled_library_dir):
        path = getter()
        if path:
            excluded.add(os.path.normcase(os.path.realpath(path)))
    return excluded


def _mtlx_is_materialx_library_dir(path, require_houdini=False):
    if not path or not os.path.isdir(path):
        return False
    has_houdini = bool(glob.glob(os.path.join(path, "houdini", "*.mtlx")))
    if require_houdini:
        if not has_houdini:
            return False
        return os.path.normcase(os.path.realpath(path)) not in _mtlx_excluded_library_dirs()
    return has_houdini or os.path.isdir(os.path.join(path, "stdlib"))


def _mtlx_resolve_houdini_library_dir(raw_path="", require_houdini=False):
    """Resolve a user path or Houdini install root to its materialx/libraries folder."""
    cleaned = (raw_path or "").strip().strip('"').strip("'")
    if not cleaned:
        return ""
    try:
        base = bpy.path.abspath(cleaned)
    except (AttributeError, RuntimeError, TypeError, ValueError):
        base = cleaned
    base = os.path.abspath(os.path.expanduser(base))
    if not os.path.isdir(base):
        return ""
    candidates = [
        base,
        os.path.join(base, "libraries"),
        os.path.join(base, "materialx", "libraries"),
        os.path.join(base, "houdini", "materialx", "libraries"),
        os.path.join(base, "Resources", "houdini", "materialx", "libraries"),
        os.path.join(
            base, "Frameworks", "Houdini.framework", "Versions", "Current",
            "Resources", "houdini", "materialx", "libraries"),
    ]
    for candidate in candidates:
        if _mtlx_is_materialx_library_dir(candidate, require_houdini=require_houdini):
            return os.path.abspath(candidate)
    return ""


def _mtlx_version_sort_key(path):
    return tuple(int(part) for part in re.findall(r"\d+", os.path.basename(path)))


def _mtlx_windows_registry_houdini_dirs():
    if os.name != "nt":
        return []
    try:
        import winreg
    except ImportError:
        return []
    paths = []
    subkeys = (
        r"SOFTWARE\Side Effects Software\Houdini",
        r"SOFTWARE\Side Effects Software\Houdini Indie",
        r"SOFTWARE\Side Effects Software\Houdini FX",
        r"SOFTWARE\Side Effects Software\Houdini Core",
        r"SOFTWARE\WOW6432Node\Side Effects Software\Houdini",
    )
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for subkey in subkeys:
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    for val_name in ("InstallPath", "ActiveVersion", ""):
                        try:
                            value, _ = winreg.QueryValueEx(key, val_name)
                        except OSError:
                            continue
                        if isinstance(value, str) and value:
                            if os.path.isdir(value):
                                paths.append(value)
                            else:
                                try:
                                    with winreg.OpenKey(key, value) as vkey:
                                        for subval in ("InstallPath", ""):
                                            try:
                                                ipath, _ = winreg.QueryValueEx(vkey, subval)
                                                if isinstance(ipath, str) and ipath:
                                                    paths.append(ipath)
                                            except OSError:
                                                pass
                                except OSError:
                                    pass
                    index = 0
                    sub_entries = []
                    while True:
                        try:
                            name = winreg.EnumKey(key, index)
                            sub_entries.append(name)
                            index += 1
                        except OSError:
                            break
                    for name in sorted(sub_entries, key=_mtlx_version_sort_key, reverse=True):
                        try:
                            with winreg.OpenKey(key, name) as vkey:
                                for subval in ("InstallPath", ""):
                                    try:
                                        ipath, _ = winreg.QueryValueEx(vkey, subval)
                                        if isinstance(ipath, str) and ipath:
                                            paths.append(ipath)
                                    except OSError:
                                        pass
                        except OSError:
                            pass
            except OSError:
                continue
    return paths


def _mtlx_houdini_install_candidates():
    """Candidate Houdini install or MaterialX library directories across platforms."""
    candidates = []
    for var in ("HFS", "HOUDINI_MTLX_PATH"):
        val = os.environ.get(var, "")
        if val:
            candidates.append(val)
    val = os.environ.get("HOUDINI_PATH", "")
    if val:
        candidates.extend(p for p in val.split(os.pathsep) if p and p != "&")

    for exe_name in ("houdini", "hython", "houdinifx", "houdinicore", "hindie", "hotl"):
        exe = shutil.which(exe_name)
        if exe:
            real_exe = os.path.realpath(exe)
            bin_dir = os.path.dirname(real_exe)
            candidates.append(os.path.dirname(bin_dir))
            candidates.append(bin_dir)

    if os.name == "nt":
        candidates.extend(_mtlx_windows_registry_houdini_dirs())
        prog_roots = []
        for env_name in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
            p = os.environ.get(env_name, "")
            if p and os.path.isdir(p):
                prog_roots.append(p)
        for root in prog_roots:
            for pattern in (
                os.path.join(root, "Side Effects Software", "Houdini*"),
                os.path.join(root, "Houdini*"),
            ):
                candidates.extend(sorted(
                    glob.glob(pattern), key=_mtlx_version_sort_key, reverse=True))
    elif sys.platform == "darwin":
        for pattern in (
            "/Applications/Houdini/Houdini*/Frameworks/Houdini.framework/Versions/Current/Resources",
            "/Applications/Houdini/Houdini*",
            "/Applications/Houdini*",
        ):
            candidates.extend(sorted(
                glob.glob(pattern), key=_mtlx_version_sort_key, reverse=True))
    else:
        for pattern in (
            "/opt/hfs*",
            "/usr/local/hfs*",
            os.path.expanduser("~/houdini*"),
        ):
            candidates.extend(sorted(
                glob.glob(pattern), key=_mtlx_version_sort_key, reverse=True))

    seen = set()
    unique = []
    for cand in candidates:
        norm = os.path.normcase(os.path.abspath(cand)) if cand else ""
        if cand and norm not in seen:
            seen.add(norm)
            unique.append(cand)
    return unique


def _mtlx_find_houdini_library_dir(custom_path=""):
    """Resolve user-supplied Houdini path or auto-detect a local Houdini install."""
    if (custom_path or "").strip():
        return _mtlx_resolve_houdini_library_dir(custom_path, require_houdini=False)
    for cand in _mtlx_houdini_install_candidates():
        resolved = _mtlx_resolve_houdini_library_dir(cand, require_houdini=True)
        if resolved:
            return resolved
    return ""


def _mtlx_resolve_library_setting(source, custom_path, houdini_path=""):
    """Library setting string for a source: ADDON / BLENDER / HOUDINI / CUSTOM.
    An empty result makes the scan fall back to the add-on's bundled folder."""
    if source == 'BLENDER':
        return _mtlx_blender_library_dir()
    if source == 'HOUDINI':
        return _mtlx_find_houdini_library_dir(houdini_path)
    if source == 'ADDON':
        return ""
    return custom_path or ""


def _mtlx_library_setting(settings):
    return _mtlx_resolve_library_setting(
        getattr(settings, "mtlx_library_source", 'ADDON'),
        getattr(settings, "mtlx_library_paths", ""),
        getattr(settings, "houdini_library_path", ""))


_MTLX_LIBRARY_SOURCE_ITEMS = [
    ('ADDON', "Add-on (bundled)",
     "The MaterialX libraries bundled inside this add-on"),
    ('BLENDER', "Blender's MaterialX",
     "The MaterialX libraries shipped with this Blender "
     "(<Blender folder>/blender.shared/materialx/libraries). Falls back to "
     "the add-on's libraries when that folder is not found"),
    ('HOUDINI', "Houdini's MaterialX",
     "The MaterialX libraries from a local Houdini installation "
     "(auto-detected or pointed to manually, e.g. "
     "C:\\Houdini\\houdini\\materialx\\libraries). "
     "Falls back to the add-on's libraries when not found"),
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
            prefs.default_library_source, prefs.default_library_paths,
            getattr(prefs, "default_houdini_library_path", ""))
    except (KeyError, AttributeError, RuntimeError):
        return _mtlx_resolve_library_setting('ADDON', _MTLX_DEFAULT_LIBRARY_PATHS)


def current_library_roots():
    return _mtlx_library_scan_roots(current_library_setting())
