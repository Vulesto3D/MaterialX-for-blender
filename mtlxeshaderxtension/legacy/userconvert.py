"""legacy/userconvert"""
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
from .convert import _mtlx_node_class_id
from .serialize import _mtlx_node_def_for, _mtlx_output_type
from ..common import state
from ..common.mode import node_mode


def _mtlx_is_mtlx_socket(socket):
    return (socket.node is not None
            and socket.node.bl_idname.startswith("MTLX_NODE_"))


_MTLX_BLENDER_SOCKET_TYPES = {"VALUE": "float", "RGBA": "color4", "VECTOR": "vector3"}


_MTLX_SEPARATE_SIZES = {"color3": 3, "color4": 4, "vector2": 2,
                        "vector3": 3, "vector4": 4}


def _mtlx_destination_type(socket):
    """MaterialX type of a link destination: MaterialX sockets carry it,
    Blender sockets (e.g. ColorRamp Fac) are mapped from their socket type."""
    if _mtlx_is_mtlx_socket(socket):
        return getattr(socket, "mtlx_type", "")
    return _MTLX_BLENDER_SOCKET_TYPES.get(socket.type, "")


def _mtlx_insert_convert_nodes(tree):
    """USER (manual+help): put a convert node on mismatched links, in the
    user's own node tree. MaterialX sources; MaterialX or Blender
    destinations (e.g. ColorRamp Fac). Direct converters ND_convert_<a>_<b>
    are used when they exist; otherwise a separate node takes the first
    channel for color/vector -> float."""
    inserted = 0
    for link in list(tree.links):
        src, dst = link.from_socket, link.to_socket
        if not _mtlx_is_mtlx_socket(src):
            continue
        from_type = _mtlx_output_type(src)
        to_type = _mtlx_destination_type(dst)
        if not from_type or not to_type or from_type == to_type:
            continue
        if not _mtlx_is_mtlx_socket(dst) and from_type == "vector2":
            # ColorRamp Fac from UV: the exporter already maps this to the
            # texture coordinate, so leave the link as it is.
            continue
        convert = None
        definition = state._MTLX_CONVERT_NODE_DEFS.get((from_type, to_type))
        if definition is not None:
            convert = tree.nodes.new(_mtlx_node_class_id(definition["name"]))
            out_index = 0
        elif to_type == "float" and from_type in _MTLX_SEPARATE_SIZES:
            sep_def = _mtlx_node_def_for(
                "separate%d" % _MTLX_SEPARATE_SIZES[from_type],
                "multioutput", input_type=from_type)
            if sep_def is None:
                continue
            convert = tree.nodes.new(_mtlx_node_class_id(sep_def["name"]))
            out_index = 0
        else:
            continue
        convert.location = (
            (src.node.location.x + dst.node.location.x) / 2.0,
            (src.node.location.y + dst.node.location.y) / 2.0)
        tree.links.remove(link)
        tree.links.new(src, convert.inputs[0])
        tree.links.new(convert.outputs[out_index], dst)
        inserted += 1
    return inserted


def _mtlx_user_convert_poll():
    try:
        settings = bpy.context.scene.usdbake
    except (AttributeError, RuntimeError):
        return None  # add-on unloaded: stop the timer
    if settings.convert_mode != "USER_HELP" or node_mode() != "LEGACY":
        return 0.5
    for material in bpy.data.materials:
        if material.use_nodes and material.node_tree is not None:
            try:
                _mtlx_insert_convert_nodes(material.node_tree)
            except (RuntimeError, ReferenceError, AttributeError):
                pass
    return 0.5
