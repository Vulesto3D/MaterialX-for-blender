"""osl/families"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from .mtlxlib import Lib, nd_outputs
from .state import _ITEMS
from . import state


FAMILY_BLOCKED_TYPES = ("surfaceshader", "volumeshader", "lightshader", "displacementshader",
                        "material", "BSDF", "EDF", "VDF")


_FAMILIES, _DEF_FAMILY = {}, {}


_VARIANT_ITEMS = {}  # never cleared: Blender keeps pointers to enum item strings


def _family_key(lib, nd):
    outs = nd_outputs(lib, nd)
    if len(outs) != 1 or outs[0][1] in FAMILY_BLOCKED_TYPES:
        return None
    cat = nd.get("node") or ""
    if re.match(r"^(separate|combine)[234]$", cat):
        return cat[:-1]
    return re.sub(r"(2d|3d)$", "", cat) or cat


def build_families(lib):
    _FAMILIES.clear()
    _DEF_FAMILY.clear()
    for name, nd in lib.nd.items():
        key = _family_key(lib, nd)
        if key is None:
            continue
        _FAMILIES.setdefault(key, []).append(name)
        _DEF_FAMILY[name] = key
    for key in _FAMILIES:
        _FAMILIES[key].sort(key=lambda n: (0 if re.search(r"3d$", lib.nd[n].get("node") or "") else 1, n.lower()))


def family_variants(nd_name):
    if not nd_name:
        return []
    key = _DEF_FAMILY.get(nd_name)
    return _FAMILIES.get(key, [nd_name]) if key else [nd_name]


def family_representative(names):
    plain = [n for n in names if not re.search(r"_\d+$", n)] or list(names)
    lib = get_lib()
    for n in plain:
        if nd_outputs(lib, lib.nd[n])[0][1] == "float":
            return n
    return plain[0]


def _is_family(name):
    key = _DEF_FAMILY.get(name)
    return bool(key) and len(_FAMILIES[key]) > 1


def get_lib():
    if state._LIB is None:
        state._LIB = Lib()
        build_families(state._LIB)
    return state._LIB


def node_items(self, context):
    """Search: one ND_ entry per family (2D/3D and type variants picked on creation) and one per single node."""
    if not _ITEMS:
        L = get_lib()
        seen = set()
        for n, nd in sorted(L.nd.items()):
            if _is_family(n):
                key = _DEF_FAMILY[n]
                if key in seen:
                    continue
                seen.add(key)
                names = _FAMILIES[key]
                rep_name = family_representative(names)
                labels = _variant_labels(names)
                _ITEMS.append((rep_name, "ND_" + key, "variants: " + ", ".join(labels[v] for v in names)))
            else:
                _ITEMS.append((n, n, f"{nd.get('node')} -> {', '.join(t for _, t in nd_outputs(L, nd))}"))
        _ITEMS.sort(key=lambda it: it[1].lower())
    return _ITEMS


def _variant_items(self, context):
    names = family_variants(self.get("mtlx_node_def", ""))
    if not names:
        return [("NONE", "(none)", "")]
    key = tuple(names)
    items = _VARIANT_ITEMS.get(key)
    if items is None:
        items = [(n, n, "") for n in names]
        _VARIANT_ITEMS[key] = items
    return items


def _osl_trees():
    for mat in bpy.data.materials:
        if mat.node_tree is not None:
            yield mat.node_tree
    for ng in bpy.data.node_groups:
        if not ng.get("mtlx_osl_internal"):
            yield ng


_LABEL_CACHE = {}


def clear_caches():
    _LABEL_CACHE.clear()


def resolve_nodedef(lib, nd_name):
    """Find matching nodedef in `lib` when switching libraries (exact, unversioned, or latest version alias)."""
    if not nd_name:
        return None
    if nd_name in lib.nd:
        return nd_name
    base = re.sub(r"_\d+(_\d+)*$", "", nd_name)
    if base in lib.nd:
        return base
    prefix = base + "_"
    candidates = sorted(
        k for k in lib.nd
        if k.startswith(prefix) and re.fullmatch(r"[\d_]+", k[len(prefix):] or ""))
    if candidates:
        return candidates[-1]
    return None


def _variant_labels(names):
    """'2D float', '3D float', ... ; duplicates get the nodedef name appended."""
    key = tuple(names)
    if key in _LABEL_CACHE:
        return _LABEL_CACHE[key]
    L = get_lib()
    base = {}
    for n in names:
        nd = L.nd[n]
        m = re.search(r"(\d)d$", nd.get("node") or "")
        dim = f"{m.group(1)}D " if m else ""
        out = nd_outputs(L, nd)[0][1]
        base[n] = f"{dim}{out}" + (" FA" if n.endswith("FA") else "")
    counts = Counter(base.values())
    labels = {n: (base[n] if counts[base[n]] == 1 else f"{base[n]} ({n[3:]})") for n in names}
    _LABEL_CACHE[key] = labels
    return labels
