"""osl/menus"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from .families import _DEF_FAMILY, _FAMILIES, _is_family, family_representative, family_variants, get_lib
from .mtlxlib import nd_outputs
from .slots import _SHADER_OUT


def _menu_entries():
    """{group title: [(nodedef to place, shown name)]}. One entry per family; shaders first, as in mtlxshader."""
    L = get_lib()
    groups, seen = {}, set()
    for n, nd in sorted(L.nd.items()):
        if _is_family(n):
            key = _DEF_FAMILY[n]
            if key in seen:
                continue
            seen.add(key)
            rep = family_representative(_FAMILIES[key])
            shown = "ND_" + key
        else:
            rep, shown = n, n
        ref = L.nd[rep]
        outs = {t for _, t in nd_outputs(L, ref)}
        g = "Shaders" if outs & _SHADER_OUT else (ref.get("nodegroup") or "other").replace("_", " ").title()
        groups.setdefault(g, []).append((rep, shown))
    for items in groups.values():
        items.sort(key=lambda it: it[1].lower())
    return dict(sorted(groups.items(), key=lambda kv: (kv[0] != "Shaders", kv[0].lower())))


def _make_group_menu(idx, title, entries):
    entries = tuple(entries)

    def draw(self, context):
        self.layout.operator_context = "INVOKE_DEFAULT"
        for rep, shown in entries:
            if _is_family(rep) and len(family_variants(rep)) > 1:
                self.layout.operator("node.mtlx_osl_pick_variant", text=shown).nodedef = rep
            else:
                self.layout.operator("node.mtlx_osl_place", text=shown).nodedef = rep

    idname = "NODE_MT_mtlx_osl_group_%d" % idx
    return type(idname, (bpy.types.Menu,), {
        "bl_idname": idname, "bl_label": title, "draw": draw, "__module__": __name__})
