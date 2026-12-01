"""nonosl/families"""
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
from .nodes import _mtlx_set_socket_value, _mtlx_socket_value_string
from ..common import state


def _mtlx_group_draw(entries):
    def draw(self, context):
        for name, node_id in entries:
            operator = self.layout.operator(
                "node.add_node", text=name, icon='NODE')
            operator.type = node_id
            operator.use_transform = True
    return draw


_MTLX_FAMILY_BLOCKED_TYPES = (
    "surfaceshader", "volumeshader", "lightshader", "displacementshader",
    "material", "BSDF", "EDF", "VDF")


_MTLX_FAMILIES = {}


_MTLX_DEF_FAMILY = {}


_MTLX_VARIANT_ITEMS = {}


def _mtlx_family_key(definition):
    """Nodes that only differ in type or 2D/3D share one family."""
    if definition["type"] in _MTLX_FAMILY_BLOCKED_TYPES:
        return None
    category = definition["category"]
    if re.match(r"^(separate|combine)[234]$", category):
        return category[:-1]
    return re.sub(r"(2d|3d)$", "", category) or category


def _mtlx_build_families():
    _MTLX_FAMILIES.clear()
    _MTLX_DEF_FAMILY.clear()
    _MTLX_VARIANT_ITEMS.clear()
    for name, definition in state._MTLX_NODE_DEFS.items():
        key = _mtlx_family_key(definition)
        if key is None:
            continue
        _MTLX_FAMILIES.setdefault(key, []).append(name)
        _MTLX_DEF_FAMILY[name] = key
    for key in list(_MTLX_FAMILIES):
        _MTLX_FAMILIES[key].sort(key=str.lower)


def _mtlx_family_variants(def_name):
    key = _MTLX_DEF_FAMILY.get(def_name)
    return _MTLX_FAMILIES.get(key, [def_name]) if key else [def_name]


def _mtlx_family_representative(names):
    plain = [name for name in names if not re.search(r"_\d+$", name)]
    names = plain or names
    for name in names:
        if state._MTLX_NODE_DEFS[name]["type"] == "float":
            return name
    return names[0]


def _mtlx_variant_items(self, context):
    names = _mtlx_family_variants(self.get("materialx_node_def", ""))
    key = tuple(names)
    items = _MTLX_VARIANT_ITEMS.get(key)
    if items is None:
        items = [(name, name[3:] if name.startswith("ND_") else name, "")
                 for name in names]
        _MTLX_VARIANT_ITEMS[key] = items
    return items


def _mtlx_variant_get(self):
    current = self.get("materialx_node_def", "")
    for index, item in enumerate(_mtlx_variant_items(self, None)):
        if item[0] == current:
            return index
    return 0


def _mtlx_variant_set(self, value):
    items = _mtlx_variant_items(self, None)
    if 0 <= value < len(items):
        _mtlx_switch_node_def(self, items[value][0])


def _mtlx_switch_node_def(node, new_name):
    """Turn a MaterialX node into another NodeDef of its family in place,
    keeping links and values for inputs/outputs that still exist."""
    definition = state._MTLX_NODE_DEFS.get(new_name)
    if definition is None or node.get("materialx_node_def") == new_name:
        return
    tree = node.id_data
    old_inputs = {}
    for socket in node.inputs:
        entry = {"type": socket.mtlx_type, "link": None, "value": None}
        if socket.is_linked and socket.links:
            entry["link"] = socket.links[0].from_socket
        else:
            try:
                entry["value"] = _mtlx_socket_value_string(socket)
            except (AttributeError, TypeError, ValueError):
                pass
        old_inputs[socket.name] = entry
    old_outputs = []
    for socket in node.outputs:
        old_outputs.append((
            socket.name,
            [link.to_socket for link in socket.links]))
    inputs = tuple(dict(item) for item in definition["inputs"])
    outputs = tuple(definition["outputs"])
    node.inputs.clear()
    node.outputs.clear()
    node["materialx_node_def"] = new_name
    node["materialx_category"] = definition["category"]
    node["materialx_type"] = definition["type"]
    node["materialx_inputs"] = json.dumps(inputs)
    node["materialx_outputs"] = json.dumps(outputs)
    for item in inputs:
        socket = node.inputs.new("MTLXNodeSocket", item["name"])
        socket.mtlx_type = item["type"]
        if item.get("value") is not None:
            _mtlx_set_socket_value(socket, item["value"])
        previous = old_inputs.get(item["name"])
        if previous is None:
            continue
        if previous["link"] is not None:
            try:
                tree.links.new(previous["link"], socket)
            except (RuntimeError, ValueError):
                pass
        elif previous["value"] is not None and previous["type"] == item["type"]:
            try:
                _mtlx_set_socket_value(socket, previous["value"])
            except (TypeError, ValueError):
                pass
    for item in outputs:
        socket = node.outputs.new("MTLXNodeSocket", item["name"])
        socket.mtlx_type = item["type"]
    for index, (name, targets) in enumerate(old_outputs):
        new_socket = node.outputs.get(name)
        if new_socket is None and len(node.outputs) == 1 and index == 0:
            new_socket = node.outputs[0]
        if new_socket is None:
            continue
        for target in targets:
            try:
                tree.links.new(new_socket, target)
            except (RuntimeError, ValueError):
                pass
    node.label = definition["category"].replace("_", " ").title()
