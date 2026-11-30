"""legacy/graph_state"""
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
from ..common.library import _mtlx_library_setting
from ..common.paths import _mtlx_temp_dir, _mtlx_viewport_resolution
from .graph_request import _mtlx_graph_request
from .graphhelp import _mtlx_graph_constant_value
from .roots import _mtlx_selected_displacement_root, _mtlx_selected_surface_root


def _mtlx_material_graph_state(material, settings, frame_value=None):
    root = _mtlx_selected_surface_root(material)
    if root is None:
        return {
            "fingerprint": "",
            "bake_fingerprint": "",
            "root_values": {},
            "category": "",
        }
    displacement_root = _mtlx_selected_displacement_root(material)
    output_dir = _mtlx_temp_dir(settings)
    if frame_value is None:
        frame_value = getattr(bpy.context.scene, "frame_current", 1.0)
    request = _mtlx_graph_request(
        root, output_dir, _mtlx_viewport_resolution(settings), _mtlx_library_setting(settings),
        material_name=material.name,
        displacement_root=displacement_root,
        frame_value=frame_value)
    source_files = []
    for node_data in request["graph"]["nodes"]:
        if node_data.get("category") not in ("image", "tiledimage"):
            continue
        file_input = next(
            (item for item in node_data.get("inputs", [])
             if item["name"] == "file"),
            None)
        path = file_input.get("value", "") if file_input else ""
        try:
            stat = os.stat(path)
            source_files.append((path, stat.st_size, stat.st_mtime_ns))
        except OSError:
            source_files.append((path, None, None))
    graph = request["graph"]
    graph_nodes = {
        item["id"]: item for item in graph["nodes"]
        if item.get("id")
    }
    root_values = {
        item["name"]: {"type": item["type"], "value": value}
        for item in graph["root"]["inputs"]
        for value in (
            _mtlx_graph_constant_value(item["connection"], graph_nodes)
            if item.get("connection") else item.get("value"),
        )
        if value is not None
    }

    def collect_bake_nodes(node_id, collected):
        if node_id in collected:
            return
        node_data = graph_nodes.get(node_id)
        if node_data is None:
            return
        collected.add(node_id)
        inputs = node_data.get("inputs", [])
        if isinstance(inputs, dict):
            input_values = inputs.values()
        else:
            input_values = inputs
        for input_data in input_values:
            connection = input_data.get("connection")
            if connection:
                collect_bake_nodes(connection.get("node"), collected)

    bake_root = dict(graph["root"])
    bake_root["inputs"] = []
    literal_inputs = set()
    bake_node_ids = set()
    for item in graph["root"]["inputs"]:
        bake_item = dict(item)
        if bake_item.get("connection"):
            literal = _mtlx_graph_constant_value(
                bake_item["connection"], graph_nodes)
            if literal is not None:
                literal_inputs.add(item["name"])
            else:
                collect_bake_nodes(
                    bake_item["connection"].get("node"), bake_node_ids)
        else:
            bake_item.pop("value", None)
        if item["name"] in literal_inputs:
            bake_item.pop("connection", None)
            bake_item.pop("value", None)
        bake_root["inputs"].append(bake_item)
    bake_graph = dict(graph)
    bake_graph["root"] = bake_root
    displacement = graph.get("displacement") or {}
    displacement_inputs = displacement.get("inputs", [])
    for item in displacement_inputs:
        connection = item.get("connection")
        if connection:
            collect_bake_nodes(connection.get("node"), bake_node_ids)
    bake_graph["nodes"] = [
        item for item in graph["nodes"]
        if item.get("id") in bake_node_ids
    ]
    payload = json.dumps(
        {"graph": graph, "source_files": source_files},
        sort_keys=True, separators=(",", ":"))
    bake_payload = json.dumps(
        {"graph": bake_graph, "source_files": source_files},
        sort_keys=True, separators=(",", ":"))
    return {
        "fingerprint": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "bake_fingerprint": hashlib.sha256(
            bake_payload.encode("utf-8")).hexdigest(),
        "root_values": root_values,
        "category": graph["root"]["category"],
    }
