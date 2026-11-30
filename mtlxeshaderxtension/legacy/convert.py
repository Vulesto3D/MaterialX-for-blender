"""legacy/convert"""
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
from ..common import state


def _mtlx_node_class_id(node_def_name):
    return "MTLX_NODE_" + re.sub(r"[^A-Za-z0-9_]", "_", node_def_name)


_MTLX_COMPONENT_TYPES = (
    "float", "color3", "color4", "vector2", "vector3", "vector4")


_MTLX_ENUM_ITEMS_CACHE = {}


def _mtlx_can_convert(source_type, target_type):
    """True when the exported graph can bridge source_type -> target_type."""
    if source_type == target_type:
        return True
    if (source_type, target_type) in state._MTLX_CONVERT_NODE_DEFS:
        return True
    return (source_type in _MTLX_COMPONENT_TYPES
            and target_type in _MTLX_COMPONENT_TYPES)


def _mtlx_compatible_defs(target_type):
    """[(node_def, exact)] for node defs that can feed target_type."""
    result = []
    for node_def in state._MTLX_NODE_DEFS.values():
        types = [output["type"] for output in node_def["outputs"]]
        if target_type in types:
            result.append((node_def, True))
        elif any(_mtlx_can_convert(item, target_type) for item in types):
            result.append((node_def, False))
    result.sort(key=lambda pair: (not pair[1], pair[0]["name"].lower()))
    return result


_MTLX_HAS_COMPAT_CACHE = {}


def _mtlx_has_compatible_node(target_type):
    key = (target_type, len(state._MTLX_NODE_DEFS))
    if key not in _MTLX_HAS_COMPAT_CACHE:
        _MTLX_HAS_COMPAT_CACHE[key] = bool(
            _mtlx_compatible_defs(target_type))
    return _MTLX_HAS_COMPAT_CACHE[key]


def _mtlx_compatible_node_items(operator, context):
    tree = getattr(context.space_data, "edit_tree", None)
    target_node = tree.nodes.get(operator.target_node) if tree else None
    target_socket = next(
        (socket for socket in target_node.inputs
         if socket.identifier == operator.target_socket),
        None) if target_node else None
    if target_socket is None:
        return _MTLX_ENUM_ITEMS_CACHE.get("", [("", "", "")])
    key = (target_socket.mtlx_type, len(state._MTLX_NODE_DEFS))
    items = _MTLX_ENUM_ITEMS_CACHE.get(key)
    if items is None:
        items = [
            (node_def["name"],
             "%s (%s)" % (node_def["category"], node_def["name"]),
             "Add a MaterialX node that can feed %s%s" % (
                 target_socket.mtlx_type,
                 "" if exact else " (type is converted automatically)"))
            for node_def, exact in _mtlx_compatible_defs(
                target_socket.mtlx_type)
        ] or [("", "No compatible node", "")]
        # Keep a reference: Blender does not copy dynamic enum strings.
        _MTLX_ENUM_ITEMS_CACHE[key] = items
    return items
