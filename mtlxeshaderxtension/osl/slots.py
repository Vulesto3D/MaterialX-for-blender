"""osl/slots"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from .families import _osl_trees, _variant_labels, family_variants, get_lib
from .mtlxlib import SHADER_OUTPUT_TYPES, nd_inputs
from .params import _enum_items


_SHADER_OUT = set(SHADER_OUTPUT_TYPES) | {"material"}


MAX_ENUM = 6  # dropdown slots per node for integer enum inputs


def _slots(node):
    try:
        return json.loads(node.get("mtlx_slots", "[]"))
    except (TypeError, ValueError):
        return []


_SLOT_ITEMS = {}


def _slot_items(i):
    def fn(self, context):
        slots = _slots(self)
        if i >= len(slots):
            return [("v0", "-", "")]
        items = [(_eid(v), str(label), "") for v, label in slots[i]["items"]]
        key = (i, tuple(items))
        cached = _SLOT_ITEMS.get(key)
        if cached is None:
            cached = items
            _SLOT_ITEMS[key] = cached
        return cached
    return fn


def _script_of(node):
    if node is None:
        return None
    if node.bl_idname == "ShaderNodeScript":
        return node
    if node.bl_idname == "MTLX_OSL_Node" and getattr(node, "node_tree", None) is not None:
        return next((n for n in node.node_tree.nodes if n.bl_idname == "ShaderNodeScript"), None)
    return None


def _slot_socket(node, sl):
    target = _script_of(node) if sl.get("is_string") else node
    if target is None:
        return None
    ident = sl.get("sock", "")
    return next((s for s in target.inputs if s.identifier == ident or s.name == ident), None)


def _slot_display(node, i):
    """Rename the enum socket to 'label: option' so the option text shows next to its number on the node."""
    slots = _slots(node)
    if i >= len(slots):
        return
    sl = slots[i]
    if sl.get("is_string"):
        return
    sock = _slot_socket(node, sl)
    if sock is None:
        return
    names = {_eid(v): str(lab) for v, lab in sl["items"]}
    target = f"{sl['label']}: {names.get(getattr(node, f'mtlx_e{i}', ''), '?')}"
    if node.bl_idname == "MTLX_OSL_Node" and getattr(node, "node_tree", None) is not None:
        item = next((it for it in node.node_tree.interface.items_tree
                     if getattr(it, "identifier", "") == sl["sock"]), None)
        if item is not None and item.name != target:
            item.name = target
    if sock.name != target:
        sock.name = target


def _slot_update(i):
    def fn(self, context):
        slots = _slots(self)
        if i >= len(slots):
            return
        sl = slots[i]
        chosen = getattr(self, f"mtlx_e{i}")
        value = next((v for v, _ in sl["items"] if _eid(v) == chosen), None)
        sock = _slot_socket(self, sl)
        if value is not None and sock is not None:
            try:
                sock.default_value = value
            except Exception:
                pass
            try:
                if sl.get("is_string") and getattr(sock, "id_data", None) is not None:
                    sock.id_data.update_tag()
                if getattr(self, "id_data", None) is not None:
                    self.id_data.update_tag()
            except Exception:
                pass
        _slot_display(self, i)
    return fn


_PICK_ITEMS = {}


def clear_caches():
    _PICK_ITEMS.clear()


def _pick_items(self, context):
    names = family_variants(self.nodedef) if self.nodedef else []
    if not names:
        return [("NONE", "(none)", "")]
    key = tuple(names)
    items = _PICK_ITEMS.get(key)
    if items is None:
        labels = _variant_labels(names)
        items = [(n, labels[n], n) for n in names]
        _PICK_ITEMS[key] = items
    return items


def _eid(v):
    if isinstance(v, str):
        return "s" + re.sub(r"\W", "_", v)
    return "v" + str(v).replace("-", "m")


def _store_slots(node, nd_name):
    """Record the integer and string enum inputs as label dropdowns on the node, with their current value."""
    L = get_lib()
    slots, socks = [], []
    script = _script_of(node)
    inmap = {}
    raw_layout = node.get("mtlx_layout")
    if raw_layout:
        try:
            inmap = json.loads(raw_layout).get("in", {})
        except (TypeError, ValueError):
            inmap = {}
    if nd_name in L.nd:
        for inp in nd_inputs(L, L.nd[nd_name]):
            t = inp.get("type")
            if t not in ("integer", "string") or len(slots) >= MAX_ENUM:
                continue
            items = _enum_items(inp)
            if not items:
                continue
            is_string = (t == "string") and (node.bl_idname == "MTLX_OSL_Node")
            search_node = script if is_string else node
            if search_node is None:
                continue
            mapped = inmap.get(inp.get("name") or "", [])
            sock = None
            if mapped:
                sock = next((s for s in search_node.inputs if s.identifier == mapped[0]), None)
            if sock is None:
                names = {inp.get("uiname") or "", inp.get("name") or "",
                         re.sub(r"[^A-Za-z0-9_]", "_", inp.get("name") or "")}
                sock = next((s for s in search_node.inputs if s.name in names or s.identifier in names), None)
            if sock is None:
                continue
            values = [[int(v) if t == "integer" else str(v), str(l)] for v, l in items]
            slots.append({
                "sock": sock.identifier,
                "label": inp.get("uiname") or inp.get("name"),
                "items": values,
                "is_string": is_string,
            })
            socks.append((sock, t))
    node["mtlx_slots"] = json.dumps(slots)
    for i, (sock, t) in enumerate(socks):
        try:
            cur = sock.default_value
            setattr(node, f"mtlx_e{i}", _eid(int(round(cur)) if t == "integer" else str(cur)))
            _slot_display(node, i)
        except (TypeError, ValueError):
            pass


def _clamp_script_sockets(node):
    """Fallback clamping on unlinked legacy ShaderNodeScript sockets."""
    raw = node.get("mtlx_ranges")
    if not raw:
        return
    try:
        ranges = json.loads(raw)
    except (TypeError, ValueError):
        return
    for ident, spec in ranges.items():
        sock = next((s for s in node.inputs if s.identifier == ident or s.name == ident), None)
        if sock is None or sock.is_linked or not hasattr(sock, "default_value"):
            continue
        lo, hi, is_int = spec
        try:
            val = float(sock.default_value)
        except (TypeError, ValueError):
            continue
        clamped = val
        if lo is not None and clamped < lo:
            clamped = float(lo)
        if hi is not None and clamped > hi:
            clamped = float(hi)
        if clamped != val:
            try:
                sock.default_value = int(round(clamped)) if is_int else clamped
            except (TypeError, ValueError):
                pass


def _sync_enum_labels(scene, depsgraph=None):
    """After any depsgraph update: sync enum dropdown labels and enforce legacy socket ranges."""
    for tree in _osl_trees():
        for node in tree.nodes:
            if node.bl_idname not in ("MTLX_OSL_Node", "ShaderNodeScript") or "mtlx_node_def" not in node:
                continue
            if node.bl_idname == "ShaderNodeScript":
                _clamp_script_sockets(node)
            elif hasattr(node, "_sync_geom_links"):
                node._sync_geom_links()
            if "mtlx_slots" not in node:
                continue
            for i, sl in enumerate(_slots(node)[:MAX_ENUM]):
                sock = _slot_socket(node, sl)
                if sock is None or not sl["items"]:
                    continue
                is_int = isinstance(sl["items"][0][0], int)
                try:
                    raw = sock.default_value
                    val = int(round(raw)) if is_int else str(raw)
                except (TypeError, ValueError):
                    continue
                names = {_eid(v): str(lab) for v, lab in sl["items"]}
                eid = _eid(val)
                if eid in names and getattr(node, f"mtlx_e{i}", None) != eid:
                    setattr(node, f"mtlx_e{i}", eid)  # its update callback also refreshes the name
                if not sl.get("is_string"):
                    target = f"{sl['label']}: {names.get(eid, '?')}"
                    if node.bl_idname == "MTLX_OSL_Node" and getattr(node, "node_tree", None) is not None:
                        item = next((it for it in node.node_tree.interface.items_tree
                                     if getattr(it, "identifier", "") == sl["sock"]), None)
                        if item is not None and item.name != target:
                            item.name = target
                    if sock.name != target:
                        sock.name = target
