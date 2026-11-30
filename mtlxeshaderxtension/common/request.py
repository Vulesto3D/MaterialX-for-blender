"""common/request"""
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


def _mtlx_update_request_texcoord_index(request):
    """request['texcoord_index'] = the one index the user's own texcoord
    nodes ask for (error when they disagree)."""
    manual_indexes = set()
    for node_data in request["graph"].get("nodes", []):
        if node_data.get("category") != "texcoord" or node_data.get("auto_uv"):
            continue
        for item in node_data.get("inputs", []):
            if item.get("name") == "index" and not item.get("connection"):
                try:
                    manual_indexes.add(int(float(item.get("value", 0))))
                except (TypeError, ValueError):
                    pass
    if len(manual_indexes) > 1:
        raise RuntimeError(
            "One MaterialX bake cannot combine different texcoord indexes "
            "(%s)" % ", ".join(str(i) for i in sorted(manual_indexes)))
    request.pop("texcoord_index", None)
    if manual_indexes:
        request["texcoord_index"] = next(iter(manual_indexes))


def _mtlx_attribute_dependent_inputs(request):
    """{surface input name: its connection} for inputs fed (directly or not)
    by a Blender Attribute node that is still a geompropvalue node."""
    graph = request["graph"]
    nodes = {node["id"]: node for node in graph.get("nodes", [])}
    memo = {}

    def depends(node_id, seen=()):
        if node_id in memo:
            return memo[node_id]
        node = nodes.get(node_id)
        if node is None or node_id in seen:
            return False
        if (node.get("category") == "geompropvalue"
                and node.get("blender_attribute")):
            memo[node_id] = True
            return True
        result = any(
            item.get("connection")
            and depends(item["connection"]["node"], seen + (node_id,))
            for item in node.get("inputs", []))
        memo[node_id] = result
        return result

    found = {}
    for item in graph["root"].get("inputs", []):
        connection = item.get("connection")
        if connection and depends(connection["node"]):
            found[item["name"]] = connection
    return nodes, found


def _mtlx_split_attribute_inputs(request, keep_indirect_baked=False):
    """Take attribute-driven surface inputs out of the bake.

    The bake plane has no mesh attributes. Inputs fed straight by an
    Attribute node are returned as {input: {attribute, output}} so the
    viewport can use a real Blender Attribute node for them. Inputs that only
    depend on an attribute further up are baked with attribute = default
    (keep_indirect_baked) or left out. Returns (direct, indirect names).
    """
    nodes, found = _mtlx_attribute_dependent_inputs(request)
    direct, indirect = {}, []
    for name, connection in found.items():
        node = nodes.get(connection["node"])
        if (node is not None and node.get("blender_attribute")
                and node.get("category") == "geompropvalue"):
            value = next((item.get("value") for item in node["inputs"]
                          if item.get("name") == "geomprop"), "")
            direct[name] = {"attribute": value,
                            "output": node.get("attribute_output", "Fac")}
        else:
            indirect.append(name)
    drop = set(direct) | (set() if keep_indirect_baked else set(indirect))
    if drop:
        root = request["graph"]["root"]
        root["inputs"] = [item for item in root.get("inputs", [])
                          if item["name"] not in drop]
    return direct, indirect


def _mtlx_uv_export_names(mesh):
    """UV map names as they appear in the exported USD: Blender renames the
    UV map set as 'active render' to 'st'; the others keep their name."""
    return ["st" if layer.active_render else layer.name
            for layer in mesh.uv_layers]


def _mtlx_geomprop_uv_to_texcoord(request, mesh):
    """Bake only: geompropvalue nodes that name a UV map of `mesh` become
    texcoord nodes of that UV map (the bake plane has no mesh attributes)."""
    names = _mtlx_uv_export_names(mesh)
    layer_names = [layer.name for layer in mesh.uv_layers]
    for node in request["graph"].get("nodes", []):
        if (node.get("category") != "geompropvalue"
                or node.get("type") not in ("vector2", "vector3")):
            continue
        geomprop = next(
            (item for item in node.get("inputs", [])
             if item.get("name") == "geomprop"
             and not item.get("connection")), None)
        if geomprop is None:
            continue
        wanted = str(geomprop.get("value", ""))
        if wanted in names:
            index = names.index(wanted)
        elif wanted in layer_names:
            index = layer_names.index(wanted)
        else:
            continue
        node["node_def"] = "ND_texcoord_" + node["type"]
        node["category"] = "texcoord"
        node["auto_uv"] = False
        node["inputs"] = [
            {"name": "index", "type": "integer", "value": str(index)}]
    _mtlx_update_request_texcoord_index(request)
