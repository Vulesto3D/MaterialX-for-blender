"""legacy/graph_request"""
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
from ..common.library import _mtlx_library_scan_roots
from ..common.request import _mtlx_update_request_texcoord_index
from ..common.state import _MTLX_UV_INPUT_NAMES
from .convert import _mtlx_can_convert
from .nodes import _mtlx_literal_parts, _mtlx_socket_value_string
from .roots import _mtlx_linked_nodes
from .serialize import (
    _first_link, _mtlx_canonical_node_def, _mtlx_node_def_for,
    _mtlx_output_name, _mtlx_output_type, _mtlx_prune_unused_outputs,
    _mtlx_serialize_node, _mtlx_texcoord_node_data, _ramp_stop_positions)
from ..common import state


def _mtlx_graph_request(
        root_node, output_dir, resolution, library_paths, material_name="",
        displacement_root=None, frame_value=1.0, keep_frame_node=False,
        allow_multi_uv=False):
    # Sync the flag from the current scene settings so the toggle is always current.
    try:
        import bpy as _bpy
        state._MTLX_USE_HOUDINI_RAMP = bool(
            getattr(getattr(_bpy.context.scene, "usdbake", None),
                    "use_houdini_ramp", False))
        state._MTLX_CONVERT_MODE = str(
            getattr(getattr(_bpy.context.scene, "usdbake", None),
                    "convert_mode", "API"))
    except Exception:
        pass
    node_by_name = {
        node.name: node for node in _mtlx_linked_nodes(root_node)
    }
    if displacement_root is not None:
        node_by_name.update({
            node.name: node
            for node in _mtlx_linked_nodes(displacement_root)
        })
    serialized = {}
    visited = set()
    texcoord_nodes = {}
    used_texcoord_ids = set()

    def default_uv_node(node_id):
        return {
            "id": node_id,
            "name": node_id,
            "node_def": "ND_texcoord_vector2",
            "category": "texcoord",
            "type": "vector2",
            "auto_uv": True,
            "inputs": [{"name": "index", "type": "integer", "value": "0"}],
            "outputs": [{"name": "out", "type": "vector2"}],
        }

    def default_uv3_connection(node_id):
        uv_id = node_id + "__default_uv3"
        serialized[uv_id] = {
            "id": uv_id,
            "name": uv_id,
            "node_def": "ND_texcoord_vector3",
            "category": "texcoord",
            "type": "vector3",
            "auto_uv": True,
            "inputs": [{"name": "index", "type": "integer", "value": "0"}],
            "outputs": [{"name": "out", "type": "vector3"}],
        }
        return {"node": uv_id, "output": "out", "type": "vector3"}

    def default_uv_connection(node_id):
        uv_id = node_id + "__default_uv"
        serialized[uv_id] = default_uv_node(uv_id)
        return {"node": uv_id, "output": "out", "type": "vector2"}

    def default_uv_x_connection(node_id):
        uv_id = node_id + "__default_uv"
        separate_id = node_id + "__default_uv_x"
        separate_def = state._MTLX_NODE_DEFS.get("ND_separate2_vector2")
        if separate_def is None:
            raise RuntimeError("MaterialX separate2 vector2 NodeDef is missing")
        serialized[uv_id] = default_uv_node(uv_id)
        serialized[separate_id] = {
            "id": separate_id,
            "name": separate_id,
            "node_def": separate_def["name"],
            "category": "separate2",
            "type": "multioutput",
            "inputs": [{
                "name": "in",
                "type": "vector2",
                "connection": {
                    "node": uv_id, "output": "out", "type": "vector2",
                },
            }],
            "outputs": separate_def["outputs"],
        }
        return {
            "node": separate_id,
            "output": "outx",
            "type": "float",
        }

    def default_normal_node(node_id, space="world"):
        return {
            "id": node_id,
            "name": node_id,
            "node_def": "ND_normal_vector3",
            "category": "normal",
            "type": "vector3",
            "inputs": [{"name": "space", "type": "string", "value": space}],
            "outputs": [{"name": "out", "type": "vector3"}],
        }

    def default_normal_connection(node_id, space="world"):
        normal_id = node_id + "__default_normal"
        serialized[normal_id] = default_normal_node(normal_id, space=space)
        return {"node": normal_id, "output": "out", "type": "vector3"}

    def normal_space_for(node_def_name, input_name):
        definition = state._MTLX_NODE_DEFS.get(node_def_name)
        if definition is None and node_def_name:
            definition = state._MTLX_NODE_DEFS.get(_mtlx_canonical_node_def(node_def_name))
        if definition is not None:
            for inp in definition.get("inputs", []):
                if inp.get("name") == input_name:
                    return "object" if inp.get("defaultgeomprop") == "Nobject" else "world"
        return "world"

    def is_default_materialx_value(node, input_name, input_data):
        try:
            definitions = json.loads(node.get("materialx_inputs", "[]"))
        except (TypeError, ValueError):
            return False
        definition = next(
            (item for item in definitions if item.get("name") == input_name),
            None)
        if definition and definition.get("defaultgeomprop"):
            try:
                return all(
                    float(part) == 0.0
                    for part in _mtlx_literal_parts(input_data.get("value", "")))
            except ValueError:
                return False
        default = definition.get("value") if definition else None
        value = input_data.get("value")
        if default is None or value is None:
            return default is None and value is None
        try:
            return [float(part) for part in _mtlx_literal_parts(default)] == [
                float(part) for part in _mtlx_literal_parts(value)]
        except ValueError:
            return str(default) == str(value)

    def build_convert_chain(connection, target_type, owner_id, name):
        """Bridge any component type to any other, in the exported graph."""
        source_type = connection["type"]
        base_id = "%s__%s__convert" % (owner_id, name)
        direct = state._MTLX_CONVERT_NODE_DEFS.get((source_type, target_type))
        if direct is not None:
            serialized[base_id] = {
                "id": base_id, "name": base_id,
                "node_def": direct["name"], "category": "convert",
                "type": target_type,
                "inputs": [{
                    "name": direct["inputs"][0]["name"],
                    "type": source_type, "connection": dict(connection),
                }],
                "outputs": direct["outputs"],
            }
            return {"node": base_id, "output": direct["outputs"][0]["name"],
                    "type": target_type}

        sizes = {"float": 1, "color3": 3, "color4": 4,
                 "vector2": 2, "vector3": 3, "vector4": 4}
        if source_type == "float":
            channels = [dict(connection)]
        else:
            count = sizes[source_type]
            sep_def = _mtlx_node_def_for(
                "separate%d" % count, "multioutput", input_type=source_type)
            if sep_def is None:
                raise RuntimeError(
                    "No MaterialX separate NodeDef for " + source_type)
            sep_id = base_id + "_sep"
            serialized[sep_id] = {
                "id": sep_id, "name": sep_id,
                "node_def": sep_def["name"],
                "category": "separate%d" % count, "type": "multioutput",
                "inputs": [{
                    "name": sep_def["inputs"][0]["name"],
                    "type": source_type, "connection": dict(connection),
                }],
                "outputs": sep_def["outputs"],
            }
            channels = [
                {"node": sep_id, "output": output["name"], "type": "float"}
                for output in sep_def["outputs"]]
        if target_type == "float":
            return channels[0]

        count = sizes[target_type]
        pad = "1.0" if target_type == "color4" else "0.0"
        constant_def = state._MTLX_NODE_DEFS.get("ND_constant_float")
        while len(channels) < count:
            if len(channels) == 1 and source_type == "float":
                channels.append(dict(channels[0]))  # replicate scalar
                continue
            pad_id = "%s_pad%d" % (base_id, len(channels))
            if constant_def is None:
                raise RuntimeError("MaterialX constant_float NodeDef is missing")
            serialized[pad_id] = {
                "id": pad_id, "name": pad_id,
                "node_def": constant_def["name"], "category": "constant",
                "type": "float",
                "inputs": [{"name": "value", "type": "float", "value": pad}],
                "outputs": constant_def["outputs"],
            }
            channels.append(
                {"node": pad_id, "output": "out", "type": "float"})
        comb_def = _mtlx_node_def_for("combine%d" % count, target_type)
        if comb_def is None:
            raise RuntimeError(
                "No MaterialX combine NodeDef for " + target_type)
        comb_id = base_id + "_comb"
        serialized[comb_id] = {
            "id": comb_id, "name": comb_id,
            "node_def": comb_def["name"],
            "category": "combine%d" % count, "type": target_type,
            "inputs": [
                {"name": definition["name"], "type": "float",
                 "connection": dict(channels[index])}
                for index, definition in enumerate(comb_def["inputs"][:count])
            ],
            "outputs": comb_def["outputs"],
        }
        return {"node": comb_id, "output": comb_def["outputs"][0]["name"],
                "type": target_type}

    convert_cache = {}

    def convert_chain(connection, target_type, owner_id, name):
        """Auto convert nodes (Convert Nodes = API only).

        One bridge per (source output, target type): two inputs fed from the
        same output share it, so no duplicate convert nodes are written.
        In USER mode nothing is added here; a type mismatch is an error and
        the user adds a MaterialX convert node.
        """
        if state._MTLX_CONVERT_MODE in ("USER", "USER_HELP"):
            raise RuntimeError(
                "Type mismatch %s -> %s on '%s': add a MaterialX convert node "
                "(Convert Nodes is set to User)" % (
                    connection["type"], target_type, name))
        key = (connection["node"], connection.get("output") or "out",
               connection["type"], target_type)
        if key not in convert_cache:
            convert_cache[key] = build_convert_chain(
                connection, target_type, owner_id, name)
        return dict(convert_cache[key])

    def resolve_ramp_alpha(connection):
        """Turn virtual ColorRamp.__alpha__ connections into real MaterialX float nodes."""
        if connection.get("output") != "__alpha__":
            return connection
        source_id = connection["node"]
        alpha_id = source_id + "__alpha"
        if alpha_id not in serialized:
            source_node = node_by_name.get(source_id)
            if not state._MTLX_USE_HOUDINI_RAMP:
                sep_def = state._MTLX_NODE_DEFS.get("ND_separate4_color4")
                def_outputs = sep_def["outputs"] if sep_def else [
                    {"name": "outr", "type": "float"},
                    {"name": "outg", "type": "float"},
                    {"name": "outb", "type": "float"},
                    {"name": "outa", "type": "float"},
                ]
                serialized[alpha_id] = {
                    "id": alpha_id,
                    "name": alpha_id,
                    "node_def": sep_def["name"] if sep_def else "ND_separate4_color4",
                    "category": "separate4",
                    "type": "multioutput",
                    "inputs": [{
                        "name": "in",
                        "type": "color4",
                        "connection": {
                            "node": source_id, "output": "out", "type": "color4",
                        },
                    }],
                    "outputs": def_outputs,
                }
            elif source_node is not None and source_node.bl_idname == "ShaderNodeValToRGB":
                elements = list(source_node.color_ramp.elements)
                if len(elements) == 1:
                    elements = [elements[0], elements[0]]
                if source_node.color_ramp.interpolation == "CONSTANT":
                    positions = _ramp_stop_positions(elements)
                    fac = source_node.inputs["Fac"]
                    fac_link = _first_link(fac)
                    factor_input = {"name": "value1", "type": "float"}
                    if fac_link is not None:
                        factor_input["connection"] = {
                            "node": fac_link.from_node.name,
                            "output": _mtlx_output_name(fac_link.from_socket),
                            "type": _mtlx_output_type(fac_link.from_socket),
                        }
                    elif abs(float(fac.default_value) - 0.5) <= 1e-8:
                        factor_input["connection"] = default_uv_x_connection(
                            source_id + "__constant_ramp_alpha")
                    else:
                        factor_input["value"] = repr(float(fac.default_value))
                    prev = None
                    first_a = repr(float(elements[0].color[3]))
                    for idx, (elem, pos) in enumerate(zip(elements[1:], positions[1:]), 1):
                        step_id = alpha_id if idx == len(elements) - 1 else "%s_step_%d" % (alpha_id, idx)
                        inputs = [
                            dict(factor_input),
                            {"name": "value2", "type": "float", "value": repr(pos)},
                            {"name": "in1", "type": "float", "value": repr(float(elem.color[3]))},
                        ]
                        if prev is None:
                            inputs.append({"name": "in2", "type": "float", "value": first_a})
                        else:
                            inputs.append({"name": "in2", "type": "float", "connection": {
                                "node": prev, "output": "out", "type": "float"}})
                        for item in inputs:
                            normalize_connection(item, step_id)
                        serialized[step_id] = {
                            "id": step_id, "name": step_id,
                            "node_def": "ND_ifgreatereq_float",
                            "category": "ifgreatereq", "type": "float",
                            "inputs": inputs,
                            "outputs": [{"name": "out", "type": "float"}],
                        }
                        prev = step_id
                else:
                    inverse_id = source_id + "__materialx_ramp_input"
                    inputs = [
                        {"name": "ramp", "type": "float", "connection": {
                            "node": inverse_id, "output": "out", "type": "float"}},
                        {"name": "num", "type": "float", "value": str(len(elements))},
                    ]
                    for idx, elem in enumerate(elements):
                        inputs.append({
                            "name": "value%d" % idx,
                            "type": "float",
                            "value": repr(float(elem.color[3])),
                        })
                    serialized[alpha_id] = {
                        "id": alpha_id, "name": alpha_id,
                        "node_def": "ND_huniformramp_float",
                        "category": "huniformramp", "type": "float",
                        "inputs": inputs,
                        "outputs": [{"name": "out", "type": "float"}],
                    }
        if not state._MTLX_USE_HOUDINI_RAMP:
            return {"node": alpha_id, "output": "outa", "type": "float"}
        return {"node": alpha_id, "output": "out", "type": "float"}

    def resolve_texcoord_output(connection):
        """Turn virtual ShaderNodeTexCoord outputs into MaterialX geometric nodes."""
        output = connection.get("output") or ""
        if not output.startswith("__texcoord_"):
            return connection
        socket_name = output[len("__texcoord_"):]
        source_id = connection["node"]
        key = (source_id, socket_name)
        if key not in texcoord_nodes:
            source_node = node_by_name.get(source_id)
            target_id = (
                source_id
                if source_id not in used_texcoord_ids and source_id not in serialized
                else "%s__texcoord_%s" % (source_id, socket_name)
            )
            used_texcoord_ids.add(target_id)
            texcoord_nodes[key] = target_id
            serialized[target_id] = _mtlx_texcoord_node_data(
                source_node, socket_name, node_id=target_id)
        return {
            "node": texcoord_nodes[key],
            "output": "out",
            "type": connection["type"],
        }

    def normalize_connection(item, owner_id):
        connection = item.get("connection")
        if not connection:
            return
        source_id = connection["node"]
        source_node = node_by_name.get(source_id)
        if source_node is not None:
            visit(source_node)
        if (connection.get("output") or "").startswith("__texcoord_"):
            connection = resolve_texcoord_output(connection)
            item["connection"] = connection
        elif source_id not in serialized:
            raise RuntimeError("Missing MaterialX source node: " + source_id)
        if connection.get("output") == "__alpha__":
            connection = resolve_ramp_alpha(connection)
            item["connection"] = connection
        source_type = connection.get("type")
        target_type = item["type"]
        if source_type and source_type != target_type:
            if not _mtlx_can_convert(source_type, target_type):
                raise RuntimeError(
                    "No MaterialX conversion from %s to %s for %s" %
                    (source_type, target_type, item["name"]))
            item["connection"] = convert_chain(
                connection, target_type, owner_id, item["name"])
            return

    def serialize_constant_color_ramp(node):
        elements = list(node.color_ramp.elements)
        if len(elements) == 1:
            elements = [elements[0], elements[0]]
        positions = _ramp_stop_positions(elements)
        factor = node.inputs["Fac"]
        factor_link = _first_link(factor)
        factor_input = {"name": "value1", "type": "float"}
        if factor_link is not None:
            link_type = _mtlx_output_type(factor_link.from_socket)
            factor_input["connection"] = {
                "node": factor_link.from_node.name,
                "output": _mtlx_output_name(factor_link.from_socket),
                "type": link_type,
            }
        elif abs(float(factor.default_value) - 0.5) <= 1e-8:
            factor_input["connection"] = default_uv_x_connection(
                node.name + "__constant_ramp")
        else:
            factor_input["value"] = repr(float(factor.default_value))

        previous_node = None
        first_color = ", ".join(
            repr(float(value)) for value in elements[0].color[:3])
        for index, (element, pos) in enumerate(zip(elements[1:], positions[1:]), 1):
            node_id = (
                node.name if index == len(elements) - 1
                else "%s__constant_step_%d" % (node.name, index))
            second_color = ", ".join(
                repr(float(value)) for value in element.color[:3])
            inputs = [
                dict(factor_input),
                {"name": "value2", "type": "float",
                 "value": repr(pos)},
                {"name": "in1", "type": "color3", "value": second_color},
            ]
            if previous_node is None:
                inputs.append({
                    "name": "in2", "type": "color3", "value": first_color,
                })
            else:
                inputs.append({
                    "name": "in2", "type": "color3",
                    "connection": {
                        "node": previous_node, "output": "out",
                        "type": "color3",
                    },
                })
            for item in inputs:
                normalize_connection(item, node_id)
            serialized[node_id] = {
                "id": node_id,
                "name": node_id,
                "node_def": "ND_ifgreatereq_color3",
                "category": "ifgreatereq",
                "type": "color3",
                "inputs": inputs,
                "outputs": [{"name": "out", "type": "color3"}],
            }
            previous_node = node_id

    def visit(node):
        if node in (root_node, displacement_root) or node.name in visited:
            return
        visited.add(node.name)
        if getattr(node, "bl_idname", "") == "ShaderNodeTexCoord":
            return
        data = _mtlx_serialize_node(node)
        if node.get("materialx_category") == "frame" and not keep_frame_node:
            constant_def = state._MTLX_NODE_DEFS.get("ND_constant_float")
            if constant_def is None:
                raise RuntimeError(
                    "MaterialX constant_float NodeDef is missing")
            serialized[node.name] = {
                "id": node.name,
                "name": node.name,
                "node_def": constant_def["name"],
                "category": "constant",
                "type": "float",
                "inputs": [{
                    "name": "value",
                    "type": "float",
                    "value": repr(float(frame_value)),
                }],
                "outputs": constant_def["outputs"],
            }
            return
        if (node.bl_idname == "ShaderNodeValToRGB"
                and node.color_ramp.interpolation == "CONSTANT"
                and state._MTLX_USE_HOUDINI_RAMP):
            serialize_constant_color_ramp(node)
            return
        if (node.bl_idname == "ShaderNodeTexImage"
                and _first_link(node.inputs["Vector"]) is None):
            uv_id = node.name + "__default_uv"
            serialized[uv_id] = default_uv_node(uv_id)
            data["inputs"].append({
                "name": "texcoord",
                "type": "vector2",
                "connection": {
                    "node": uv_id, "output": "out", "type": "vector2",
                },
            })
        elif node.get("materialx_category") in ("image", "tiledimage"):
            coord_input = next(
                (item for item in data["inputs"]
                 if item["name"] in _MTLX_UV_INPUT_NAMES),
                None)
            if coord_input is not None and not coord_input.get("connection"):
                data["inputs"].remove(coord_input)
                uv_id = node.name + "__default_uv"
                serialized[uv_id] = default_uv_node(uv_id)
                data["inputs"].append({
                    "name": coord_input["name"],
                    "type": coord_input["type"],
                    "connection": {
                        "node": uv_id, "output": "out", "type": "vector2",
                    },
                })
        elif node.get("materialx_node_def"):
            for coord_input in data["inputs"]:
                if (coord_input["name"] not in _MTLX_UV_INPUT_NAMES
                        or coord_input["type"] != "vector2"
                        or coord_input.get("connection")
                        or not is_default_materialx_value(
                            node, coord_input["name"], coord_input)):
                    continue
                coord_input.pop("value", None)
                coord_input["connection"] = default_uv_connection(node.name)
            # An empty 3D 'position' (unifiednoise3d, noise3d, ...) would
            # fall back to object-space position, which differs between the
            # bake plane and the real mesh. Drive it from the UV map instead.
            if "ND_texcoord_vector3" in state._MTLX_NODE_DEFS:
                try:
                    node_inputs = json.loads(
                        node.get("materialx_inputs", "[]"))
                except (TypeError, ValueError):
                    node_inputs = []
                for definition in node_inputs:
                    if (definition.get("name") != "position"
                            or definition.get("type") != "vector3"):
                        continue
                    existing = next(
                        (item for item in data["inputs"]
                         if item["name"] == "position"), None)
                    if existing is not None and existing.get("connection"):
                        continue
                    offset = None
                    if existing is not None:
                        # A typed constant (e.g. 0, 0, 2.61) is an offset on
                        # top of the UVs, not a fixed sample point.
                        try:
                            parts = [float(part) for part in
                                     _mtlx_literal_parts(
                                         existing.get("value", ""))]
                        except ValueError:
                            parts = []
                        if any(part != 0.0 for part in parts):
                            offset = existing.get("value")
                        data["inputs"].remove(existing)
                    connection = default_uv3_connection(node.name)
                    add_def = state._MTLX_NODE_DEFS.get("ND_add_vector3")
                    if offset is not None and add_def is not None:
                        add_id = node.name + "__position_offset"
                        serialized[add_id] = {
                            "id": add_id,
                            "name": add_id,
                            "node_def": "ND_add_vector3",
                            "category": "add",
                            "type": "vector3",
                            "inputs": [
                                {"name": "in1", "type": "vector3",
                                 "connection": connection},
                                {"name": "in2", "type": "vector3",
                                 "value": offset},
                            ],
                            "outputs": [{"name": "out", "type": "vector3"}],
                        }
                        connection = {"node": add_id, "output": "out",
                                      "type": "vector3"}
                    data["inputs"].append({
                        "name": "position",
                        "type": "vector3",
                        "connection": connection,
                    })
        if (node.bl_idname == "ShaderNodeMapping"
                and _first_link(node.inputs["Vector"]) is None
                and all(abs(float(part)) < 1e-9
                        for part in node.inputs["Vector"].default_value)):
            data["inputs"][0]["connection"] = default_uv_connection(node.name)
        elif node.get("materialx_category") in ("UsdTransform2d", "rotate2d"):
            transform_input = next(
                (item for item in data["inputs"] if item["name"] == "in"),
                None)
            # Only an untouched (default 0) input falls back to the UVs; a
            # value the user typed (e.g. 0, 0.53) is kept as the input.
            if (transform_input is not None
                    and not transform_input.get("connection")
                    and is_default_materialx_value(
                        node, "in", transform_input)):
                transform_input.pop("value", None)
                transform_input["connection"] = default_uv_connection(node.name)

        if node.get("materialx_category") in ("huniformramp", "ramp_gradient"):
            factor_name = (
                "ramp" if node.get("materialx_category") == "huniformramp"
                else "x")
            factor_input = next(
                (item for item in data["inputs"]
                 if item["name"] == factor_name),
                None)
            if (factor_input is not None
                    and not factor_input.get("connection")
                    and is_default_materialx_value(
                        node, factor_name, factor_input)):
                factor_input.pop("value", None)
                factor_input["connection"] = default_uv_x_connection(node.name)

        if node.bl_idname == "ShaderNodeValToRGB":
            fac = node.inputs["Fac"]
            fac_link = _first_link(fac)

            if state._MTLX_USE_HOUDINI_RAMP:
                # Houdini path: build hinvlinear node to map positions, then connect to huniformramp
                inverse_id = node.name + "__materialx_ramp_input"
                inverse_inputs = []
                if fac_link is not None:
                    link_type = _mtlx_output_type(fac_link.from_socket)
                    inverse_inputs.append({
                        "name": "ramp",
                        "type": "float",
                        "connection": {
                            "node": fac_link.from_node.name,
                            "output": _mtlx_output_name(fac_link.from_socket),
                            "type": link_type,
                        },
                    })
                elif abs(float(fac.default_value) - 0.5) > 1e-8:
                    inverse_inputs.append({
                        "name": "ramp",
                        "type": "float",
                        "value": repr(float(fac.default_value)),
                    })
                else:
                    inverse_inputs.append({
                        "name": "ramp",
                        "type": "float",
                        "connection": default_uv_x_connection(inverse_id),
                    })
                elements = list(node.color_ramp.elements)
                if len(elements) == 1:
                    elements = [elements[0], elements[0]]
                positions = _ramp_stop_positions(elements)
                inverse_inputs.append({
                    "name": "num", "type": "float", "value": str(len(elements))
                })
                # hinvlinear reads key1..key9 (1-based). Unused keys are
                # padded with 1.0, as in the reference Houdini ramp file.
                for index in range(max(9, len(elements))):
                    key_value = (positions[index]
                                 if index < len(positions) else 1.0)
                    inverse_inputs.append({
                        "name": "key%d" % (index + 1),
                        "type": "float",
                        "value": repr(key_value),
                    })
                for item in inverse_inputs:
                    normalize_connection(item, inverse_id)
                serialized[inverse_id] = {
                    "id": inverse_id,
                    "name": inverse_id,
                    "node_def": "ND_hinvlinear_float",
                    "category": "hinvlinear",
                    "type": "float",
                    "inputs": inverse_inputs,
                    "outputs": [{"name": "out", "type": "float"}],
                }
                data["inputs"].append({
                    "name": "ramp",
                    "type": "float",
                    "connection": {
                        "node": inverse_id, "output": "out", "type": "float",
                    },
                })
            else:
                # Standard MaterialX path: ND_ramp (procedural2d node='ramp', NOT nd_ramp_gradient)
                # Input 'texcoord' (vector2) drives the ramp.
                if fac_link is not None:
                    link_type = _mtlx_output_type(fac_link.from_socket)
                    if link_type == "vector2":
                        data["inputs"].append({
                            "name": "texcoord",
                            "type": "vector2",
                            "connection": {
                                "node": fac_link.from_node.name,
                                "output": _mtlx_output_name(fac_link.from_socket),
                                "type": "vector2",
                            },
                        })
                    else:
                        comb_id = node.name + "__ramp_coord"
                        comb_inputs = [
                            {
                                "name": "in1",
                                "type": "float",
                                "connection": {
                                    "node": fac_link.from_node.name,
                                    "output": _mtlx_output_name(fac_link.from_socket),
                                    "type": link_type,
                                },
                            },
                            {
                                "name": "in2",
                                "type": "float",
                                "value": "0.0",
                            },
                        ]
                        for item in comb_inputs:
                            normalize_connection(item, comb_id)
                        serialized[comb_id] = {
                            "id": comb_id,
                            "name": comb_id,
                            "node_def": "ND_combine2_vector2",
                            "category": "combine2",
                            "type": "vector2",
                            "inputs": comb_inputs,
                            "outputs": [{"name": "out", "type": "vector2"}],
                        }
                        data["inputs"].append({
                            "name": "texcoord",
                            "type": "vector2",
                            "connection": {
                                "node": comb_id,
                                "output": "out",
                                "type": "vector2",
                            },
                        })
                elif abs(float(fac.default_value) - 0.5) > 1e-8:
                    data["inputs"].append({
                        "name": "texcoord",
                        "type": "vector2",
                        "value": "%s, 0.0" % repr(float(fac.default_value)),
                    })
                else:
                    data["inputs"].append({
                        "name": "texcoord",
                        "type": "vector2",
                        "connection": default_uv_connection(node.name),
                    })
        if (data.get("category") in ("flake2d", "flake3d")
                and not any(item["name"] == "bitangent" for item in data["inputs"])):
            # bitangent = normal x tangent, so no bitangent stream is needed
            normal_id = node.name + "__flake_normal"
            tangent_id = node.name + "__flake_tangent"
            cross_id = node.name + "__flake_bitangent"
            for geom_id, category in ((normal_id, "normal"), (tangent_id, "tangent")):
                serialized[geom_id] = {
                    "id": geom_id, "name": geom_id,
                    "node_def": "ND_%s_vector3" % category,
                    "category": category, "type": "vector3",
                    "inputs": [{"name": "space", "type": "string", "value": "world"}],
                    "outputs": [{"name": "out", "type": "vector3"}],
                }
            serialized[cross_id] = {
                "id": cross_id, "name": cross_id,
                "node_def": "ND_crossproduct_vector3",
                "category": "crossproduct", "type": "vector3",
                "inputs": [
                    {"name": "in1", "type": "vector3", "connection": {
                        "node": normal_id, "output": "out", "type": "vector3"}},
                    {"name": "in2", "type": "vector3", "connection": {
                        "node": tangent_id, "output": "out", "type": "vector3"}},
                ],
                "outputs": [{"name": "out", "type": "vector3"}],
            }
            data["inputs"].append({
                "name": "bitangent", "type": "vector3",
                "connection": {"node": cross_id, "output": "out", "type": "vector3"}})
        norm_input = next(
            (item for item in data["inputs"]
             if item["name"] in ("normal", "geometry_normal") and item.get("type") == "vector3"),
            None)
        node_def_name = node.get("materialx_node_def") or data.get("node_def", "")
        if norm_input is not None:
            if not norm_input.get("connection"):
                norm_input.pop("value", None)
                norm_input["connection"] = default_normal_connection(
                    node.name, space=normal_space_for(node_def_name, norm_input["name"]))
        elif data.get("category") in ("bump", "normalmap"):
            data["inputs"].append({
                "name": "normal",
                "type": "vector3",
                "connection": default_normal_connection(
                    node.name, space=normal_space_for(node_def_name, "normal")),
            })
        else:
            definition = state._MTLX_NODE_DEFS.get(node_def_name)
            if definition is None and node_def_name:
                definition = state._MTLX_NODE_DEFS.get(_mtlx_canonical_node_def(node_def_name))
            if definition is not None:
                norm_inp = next(
                    (inp for inp in definition.get("inputs", [])
                     if inp.get("name") in ("normal", "geometry_normal") and inp.get("type") == "vector3"),
                    None)
                if norm_inp is not None:
                    norm_name = norm_inp.get("name")
                    data["inputs"].append({
                        "name": norm_name,
                        "type": "vector3",
                        "connection": default_normal_connection(
                            node.name, space=normal_space_for(node_def_name, norm_name)),
                    })
        for item in data["inputs"]:
            normalize_connection(item, node.name)
        serialized[node.name] = data

    def serialize_root_inputs(shader_node):
        root_inputs = []
        for definition in json.loads(shader_node.get("materialx_inputs", "[]")):
            socket = shader_node.inputs.get(definition["name"])
            if socket is None:
                continue
            item = {
                "name": definition["name"],
                "type": definition["type"],
            }
            link = _first_link(socket)
            if link is not None:
                visit(link.from_node)
                item["connection"] = {
                    "node": link.from_node.name,
                    "output": _mtlx_output_name(link.from_socket),
                    "type": _mtlx_output_type(link.from_socket),
                }
                normalize_connection(item, shader_node.name)
            elif definition.get("value") is not None or socket.mtlx_type in (
                    "float", "integer", "boolean", "color3", "color4",
                    "vector2", "vector3", "vector4"):
                item["value"] = _mtlx_socket_value_string(socket)
            elif socket.mtlx_type == "filename" and socket.string_value:
                item["value"] = bpy.path.abspath(socket.string_value)
            if (definition.get("defaultgeomprop")
                    and not item.get("connection")
                    and not (definition["type"] == "vector2"
                             and definition["name"] in _MTLX_UV_INPUT_NAMES)):
                # Untouched (0) values keep the node's default geometry property
                # (Nworld, Tworld, ...); non-zero user values are exported.
                try:
                    if all(float(part) == 0.0 for part in _mtlx_literal_parts(
                            item.get("value", ""))):
                        continue
                except ValueError:
                    pass
            if item.get("connection") or item.get("value") is not None:
                root_inputs.append(item)
        return root_inputs

    root_inputs = serialize_root_inputs(root_node)

    root_data = {
        "id": root_node.name,
        "name": (material_name + "_" if material_name else "") + root_node.name,
        "node_def": _mtlx_canonical_node_def(root_node.get("materialx_node_def", "")),
        "category": root_node.get("materialx_category", ""),
        "type": root_node.get("materialx_type", ""),
        "inputs": root_inputs,
    }
    root_norm_input = next(
        (item for item in root_data["inputs"]
         if item["name"] in ("normal", "geometry_normal") and item.get("type") == "vector3"),
        None)
    root_def = root_data.get("node_def", "")
    if root_norm_input is not None:
        if not root_norm_input.get("connection"):
            root_norm_input.pop("value", None)
            root_norm_input["connection"] = default_normal_connection(
                root_data["id"], space=normal_space_for(root_def, root_norm_input["name"]))
            normalize_connection(root_norm_input, root_data["id"])
    else:
        root_cat = root_data.get("category", "")
        defn = state._MTLX_NODE_DEFS.get(root_def) or state._MTLX_NODE_DEFS.get(_mtlx_canonical_node_def(root_def))
        has_norm = False
        norm_name = "geometry_normal" if (root_cat == "open_pbr_surface" or "open_pbr_surface" in root_def) else "normal"
        if defn is not None:
            has_norm = any(
                inp.get("name") in ("normal", "geometry_normal") and inp.get("type") == "vector3"
                for inp in defn.get("inputs", [])
            )
            if has_norm:
                norm_name = next(
                    inp.get("name") for inp in defn.get("inputs", [])
                    if inp.get("name") in ("normal", "geometry_normal") and inp.get("type") == "vector3"
                )
        elif root_cat in ("open_pbr_surface", "standard_surface", "gltf_pbr", "usd_preview_surface", "disney_principled"):
            has_norm = True

        if has_norm:
            norm_item = {
                "name": norm_name,
                "type": "vector3",
                "connection": default_normal_connection(
                    root_data["id"], space=normal_space_for(root_def, norm_name)),
            }
            normalize_connection(norm_item, root_data["id"])
            root_data["inputs"].append(norm_item)
    displacement_data = None
    if displacement_root is not None:
        if displacement_root.get("materialx_type") != "displacementshader":
            raise RuntimeError("MaterialX Output.Displacement needs a displacement shader")
        displacement_inputs = serialize_root_inputs(displacement_root)
        displacement_input = next(
            (item for item in displacement_inputs
             if item["name"] == "displacement"),
            None)
        if displacement_input is None or displacement_input["type"] != "float":
            raise RuntimeError(
                "Only scalar MaterialX displacement is supported")
        if (not allow_multi_uv and any(
                item.get("connection") for item in displacement_inputs
                if item["name"] == "scale")):
            raise RuntimeError(
                "Displacement scale must be a constant value for baking")
        displacement_data = {
            "node_def": _mtlx_canonical_node_def(displacement_root.get("materialx_node_def", "")),
            "category": displacement_root.get("materialx_category", ""),
            "type": displacement_root.get("materialx_type", ""),
            "inputs": displacement_inputs,
        }
    # Visit order is upstream-first so MaterialX connections always target
    # nodes that have already been created in the generated nodegraph.
    ordered_nodes = list(serialized.values())
    _mtlx_prune_unused_outputs(
        ordered_nodes, root_data, displacement_data)
    request = {
        "library_paths": _mtlx_library_scan_roots(library_paths),
        "output_dir": output_dir,
        "resolution": resolution,
        "graph": {"root": root_data, "nodes": ordered_nodes},
    }
    uv_maps = {
        node_data.get("uv_map")
        for node_data in ordered_nodes
        if node_data.get("uv_map")
    }
    if len(uv_maps) > 1 and not allow_multi_uv:
        raise RuntimeError(
            "One MaterialX bake cannot combine different named UV maps")
    if uv_maps:
        request["uv_map"] = next(iter(uv_maps))
    _mtlx_update_request_texcoord_index(request)
    if displacement_data is not None:
        request["graph"]["displacement"] = displacement_data
    return request
