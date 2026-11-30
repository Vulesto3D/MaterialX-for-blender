"""legacy/serialize"""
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
from ..common.state import _MTLX_ALL_NODEDEF_NAMES, _MTLX_UV_INPUT_NAMES
from .graphhelp import _MTLX_MATH_OPERATIONS
from .nodes import _mtlx_literal_parts, _mtlx_socket_value_string
from ..common import state


def _follow_link(link):
    """Skip NodeReroute nodes; return None for muted or dangling links."""
    guard = 0
    while link is not None and guard < 64:
        if getattr(link, "is_muted", False):
            return None
        from_node = getattr(link, "from_node", None)
        if from_node is None:
            return None
        if getattr(from_node, "bl_idname", "") != "NodeReroute":
            return link
        sockets = getattr(from_node, "inputs", ())
        if not len(sockets) or not sockets[0].links:
            return None
        link = sockets[0].links[0]
        guard += 1
    return None


def _first_link(socket):
    if socket is None:
        return None
    for raw in getattr(socket, "links", ()):
        link = _follow_link(raw)
        if link is not None:
            return link
    return None


def _linked_output_names(node):
    """Output socket names of `node` that have at least one active link (through reroutes)."""
    names = set()
    tree = getattr(node, "id_data", None)
    if tree is not None and hasattr(tree, "links"):
        for link in tree.links:
            if getattr(link, "is_muted", False):
                continue
            resolved = _follow_link(link)
            if resolved is not None and resolved.from_node == node:
                names.add(resolved.from_socket.name)
    for out_socket in getattr(node, "outputs", ()):
        for link in getattr(out_socket, "links", ()):
            if not getattr(link, "is_muted", False):
                names.add(out_socket.name)
    return names


def _ramp_stop_positions(elements):
    """Strictly increasing stop positions clamped to [0, 1]."""
    positions = [min(1.0, max(0.0, float(el.position))) for el in elements]
    for i in range(1, len(positions)):
        if positions[i] <= positions[i - 1]:
            positions[i] = min(1.0, positions[i - 1] + 1e-6)
    for i in range(len(positions) - 2, -1, -1):
        if positions[i] >= positions[i + 1]:
            positions[i] = max(0.0, positions[i + 1] - 1e-6)
    if any(right <= left for left, right in zip(positions, positions[1:])):
        raise RuntimeError("ColorRamp stop positions must be strictly increasing")
    return positions


_TEXCOORD_SOCKET_SPECS = {
    "UV": {
        "node_def": "ND_texcoord_vector2",
        "category": "texcoord",
        "type": "vector2",
        "auto_uv": True,
        "inputs": [{"name": "index", "type": "integer", "value": "0"}],
        "outputs": [{"name": "out", "type": "vector2"}],
    },
    "Object": {
        "node_def": "ND_position_vector3",
        "category": "position",
        "type": "vector3",
        "inputs": [{"name": "space", "type": "string", "value": "object"}],
        "outputs": [{"name": "out", "type": "vector3"}],
    },
    "Normal": {
        "node_def": "ND_normal_vector3",
        "category": "normal",
        "type": "vector3",
        "inputs": [{"name": "space", "type": "string", "value": "object"}],
        "outputs": [{"name": "out", "type": "vector3"}],
    },
}


def _mtlx_texcoord_spec(output_name):
    spec = _TEXCOORD_SOCKET_SPECS.get(output_name)
    if spec is None:
        raise RuntimeError(
            "Texture Coordinate output '%s' is not supported for MaterialX "
            "export (supported: %s)" % (
                output_name, ", ".join(_TEXCOORD_SOCKET_SPECS)))
    return spec


def _mtlx_texcoord_node_data(node, output_name, node_id=None):
    spec = _mtlx_texcoord_spec(output_name)
    target_id = node_id or getattr(node, "name", "TexCoord")
    result = {
        "id": target_id,
        "name": target_id,
        "node_def": spec["node_def"],
        "category": spec["category"],
        "type": spec["type"],
        "inputs": [dict(item) for item in spec["inputs"]],
        "outputs": [dict(item) for item in spec["outputs"]],
    }
    if spec.get("auto_uv"):
        result["auto_uv"] = True
    return result


def _mtlx_output_type(socket):
    value_type = getattr(socket, "mtlx_type", "")
    if value_type:
        return value_type
    from ..osl.mtlxgraph import osl_output_info
    info = osl_output_info(socket)
    if info is not None:
        return info[1]
    node = socket.node
    if node.bl_idname in ("ShaderNodeValue", "ShaderNodeMath",
                          "ShaderNodeSeparateXYZ",
                          "ShaderNodeSeparateColor", "ShaderNodeSeparateRGB"):
        return "float"
    if node.bl_idname in ("ShaderNodeRGB", "ShaderNodeCombineColor",
                          "ShaderNodeCombineRGB"):
        return "color3"
    if node.bl_idname in ("ShaderNodeCombineXYZ", "ShaderNodeNormalMap",
                          "ShaderNodeBump"):
        return "vector3"
    if node.bl_idname == "ShaderNodeDisplacement":
        return "displacementshader"
    if node.bl_idname == "ShaderNodeMapping" and socket.name == "Vector":
        return "vector2"
    if node.bl_idname == "ShaderNodeVectorMath":
        return "float" if socket.name == "Value" else "vector3"
    if node.bl_idname == "ShaderNodeTexImage":
        if socket.name == "Color":
            return "color3"
        if socket.name == "Alpha":
            return "float"
    if node.bl_idname == "ShaderNodeValToRGB":
        if socket.name == "Color":
            return "color3" if state._MTLX_USE_HOUDINI_RAMP else "color4"
        if socket.name == "Alpha":
            return "float"
    if node.bl_idname == "ShaderNodeMix":
        data_type = getattr(node, "data_type", "FLOAT")
        return {"FLOAT": "float", "VECTOR": "vector3", "RGBA": "color3"}.get(
            data_type, "float")
    if node.bl_idname == "ShaderNodeTexCoord":
        return _mtlx_texcoord_spec(socket.name)["type"]
    if node.bl_idname == "ShaderNodeUVMap":
        if socket.name != "UV":
            raise RuntimeError(
                "UV Map output '%s' is not supported for MaterialX export "
                "(supported: UV)" % socket.name)
        return "vector2"
    if node.bl_idname == "ShaderNodeAttribute":
        return {"Color": "color3", "Vector": "vector3",
                "Fac": "float", "Alpha": "float"}.get(socket.name, "float")
    raise RuntimeError(
        "Blender output %s on %s is not supported for MaterialX baking" %
        (socket.name, node.bl_idname))


def _mtlx_output_name(socket):
    from ..osl.mtlxgraph import osl_output_info
    info = osl_output_info(socket)
    if info is not None:
        return info[0]
    if socket.node.bl_idname == "ShaderNodeSeparateXYZ":
        vector = socket.node.inputs["Vector"]
        link = _first_link(vector)
        input_type = _mtlx_output_type(link.from_socket) if link else "vector3"
        output_names = (
            {"X": "outr", "Y": "outg", "Z": "outb"}
            if input_type in ("color3", "color4") else
            {"X": "outx", "Y": "outy", "Z": "outz"})
        return output_names.get(socket.name, "outx")
    if socket.node.bl_idname in ("ShaderNodeSeparateColor", "ShaderNodeSeparateRGB"):
        return {
            "Red": "outr", "R": "outr",
            "Green": "outg", "G": "outg",
            "Blue": "outb", "B": "outb",
        }.get(socket.name, "outr")
    if socket.node.bl_idname == "ShaderNodeValToRGB" and socket.name == "Alpha":
        return "__alpha__"
    if socket.node.bl_idname == "ShaderNodeTexCoord":
        _mtlx_texcoord_spec(socket.name)
        return "__texcoord_" + socket.name
    if socket.node.bl_idname in (
            "ShaderNodeTexImage", "ShaderNodeValToRGB",
            "ShaderNodeUVMap", "ShaderNodeValue",
            "ShaderNodeRGB", "ShaderNodeCombineXYZ", "ShaderNodeCombineColor",
            "ShaderNodeCombineRGB", "ShaderNodeMath",
            "ShaderNodeVectorMath", "ShaderNodeMapping",
            "ShaderNodeAttribute", "ShaderNodeNormalMap",
            "ShaderNodeBump", "ShaderNodeDisplacement", "ShaderNodeMix"):
        return "out"
    return socket.name


def _mtlx_native_value(socket, value_type):
    value = getattr(socket, "default_value", 0.0)
    if value_type == "boolean":
        return "true" if bool(value) else "false"
    if value_type == "integer":
        return str(int(value))
    if value_type in ("float", "angle"):
        return repr(float(value))
    if value_type in ("color3", "color4", "vector2", "vector3", "vector4"):
        size = {
            "color3": 3, "vector2": 2, "vector3": 3,
            "color4": 4, "vector4": 4,
        }[value_type]
        values = list(value)
        return ", ".join(repr(float(item)) for item in values[:size])
    return str(value)


def _mtlx_node_def_for(category, output_type, input_type=None):
    candidates = [
        definition for definition in state._MTLX_NODE_DEFS.values()
        if definition["category"] == category
        and definition["type"] == output_type
        and (input_type is None or
             (definition["inputs"]
              and definition["inputs"][0]["type"] == input_type))
    ]
    return sorted(candidates, key=lambda item: item["name"])[0] if candidates else None


def _mtlx_serialize_input(socket, name, value_type):
    item = {"name": name, "type": value_type}
    link = _first_link(socket)
    if link is not None:
        item["connection"] = {
            "node": link.from_node.name,
            "output": _mtlx_output_name(link.from_socket),
            "type": _mtlx_output_type(link.from_socket),
        }
    elif hasattr(socket, "default_value"):
        item["value"] = _mtlx_native_value(socket, value_type)
    return item


def _mtlx_serialize_node(node):
    if not node.get("materialx_node_def"):
        if node.bl_idname == "ShaderNodeValue":
            return {
                "id": node.name,
                "name": node.name,
                "node_def": "ND_constant_float",
                "category": "constant_float",
                "type": "float",
                "inputs": [{
                    "name": "value", "type": "float",
                    "value": repr(float(node.outputs["Value"].default_value)),
                }],
                "outputs": [{"name": "out", "type": "float"}],
            }

        if node.bl_idname == "ShaderNodeRGB":
            color = node.outputs["Color"].default_value
            return {
                "id": node.name,
                "name": node.name,
                "node_def": "ND_constant_color3",
                "category": "constant_color3",
                "type": "color3",
                "inputs": [{
                    "name": "value", "type": "color3",
                    "value": ", ".join(repr(float(value)) for value in color[:3]),
                }],
                "outputs": [{"name": "out", "type": "color3"}],
            }

        if node.bl_idname in ("ShaderNodeMath", "ShaderNodeVectorMath"):
            if node.bl_idname == "ShaderNodeMath":
                operation = {
                    value: key for key, value in _MTLX_MATH_OPERATIONS.items()
                }.get(node.operation)
                output_type = "float"
            else:
                operation = {
                    "ADD": "add", "SUBTRACT": "subtract",
                    "MULTIPLY": "multiply", "DIVIDE": "divide",
                    "DOT_PRODUCT": "dotproduct", "CROSS_PRODUCT": "crossproduct",
                    "NORMALIZE": "normalize", "LENGTH": "length",
                    "DISTANCE": "distance", "SCALE": "scale",
                }.get(node.operation)
                output_type = (
                    "float" if node.operation in ("DOT_PRODUCT", "LENGTH")
                    else "vector3")
            if operation is None:
                raise RuntimeError(
                    "%s operation '%s' is not supported for MaterialX baking" %
                    (node.bl_idname, node.operation))
            definition = _mtlx_node_def_for(operation, output_type)
            if definition is None:
                raise RuntimeError(
                    "No MaterialX NodeDef for %s with output type %s" %
                    (operation, output_type))
            inputs = []
            for index, input_def in enumerate(definition["inputs"]):
                if index >= len(node.inputs):
                    break
                inputs.append(_mtlx_serialize_input(
                    node.inputs[index], input_def["name"], input_def["type"]))
            return {
                "id": node.name,
                "name": node.name,
                "node_def": definition["name"],
                "category": operation,
                "type": output_type,
                "inputs": inputs,
                "outputs": definition["outputs"],
            }

        if node.bl_idname == "ShaderNodeMix":
            data_type = getattr(node, "data_type", "FLOAT")
            mtlx_type = {
                "FLOAT": "float",
                "VECTOR": "vector3",
                "RGBA": "color3",
            }.get(data_type)
            if mtlx_type is None:
                raise RuntimeError(
                    "Mix node data type '%s' is not supported for MaterialX" % data_type)
            definition = _mtlx_node_def_for("mix", mtlx_type)
            def_name = definition["name"] if definition else ("ND_mix_" + mtlx_type)
            def_outputs = definition["outputs"] if definition else [{"name": "out", "type": mtlx_type}]
            # Find sockets by type for Blender 3.4+ ShaderNodeMix (Factor, A, B may repeat by data_type)
            typed_inputs = [
                s for s in node.inputs
                if (data_type == "FLOAT" and s.type == 'VALUE' and s.name in ("A", "B"))
                or (data_type == "VECTOR" and s.type == 'VECTOR' and s.name in ("A", "B"))
                or (data_type == "RGBA" and s.type == 'RGBA' and s.name in ("A", "B"))
            ]
            sock_a = next((s for s in typed_inputs if s.name == "A"), node.inputs.get("A"))
            sock_b = next((s for s in typed_inputs if s.name == "B"), node.inputs.get("B"))
            sock_fac = next((s for s in node.inputs if s.name == "Factor" and s.type == 'VALUE'), node.inputs.get("Factor"))
            inputs = []
            if sock_b is not None:
                inputs.append(_mtlx_serialize_input(sock_b, "fg", mtlx_type))
            if sock_a is not None:
                inputs.append(_mtlx_serialize_input(sock_a, "bg", mtlx_type))
            if sock_fac is not None:
                inputs.append(_mtlx_serialize_input(sock_fac, "mix", "float"))
            return {
                "id": node.name,
                "name": node.name,
                "node_def": def_name,
                "category": "mix",
                "type": mtlx_type,
                "inputs": inputs,
                "outputs": def_outputs,
            }

        if node.bl_idname == "ShaderNodeCombineXYZ":
            definition = _mtlx_node_def_for("combine3", "vector3")
            if definition is None:
                raise RuntimeError("MaterialX combine3 vector3 NodeDef is missing")
            inputs = [
                _mtlx_serialize_input(node.inputs[socket_name], input_def["name"],
                                      input_def["type"])
                for socket_name, input_def in zip(
                    ("X", "Y", "Z"), definition["inputs"])
            ]
            return {
                "id": node.name, "name": node.name,
                "node_def": definition["name"], "category": "combine3",
                "type": "vector3", "inputs": inputs,
                "outputs": definition["outputs"],
            }

        if node.bl_idname in ("ShaderNodeCombineColor", "ShaderNodeCombineRGB"):
            definition = _mtlx_node_def_for("combine3", "color3")
            def_name = definition["name"] if definition else "ND_combine3_color3"
            def_inputs = definition["inputs"] if definition else [
                {"name": "in1", "type": "float"},
                {"name": "in2", "type": "float"},
                {"name": "in3", "type": "float"},
            ]
            def_outputs = definition["outputs"] if definition else [{"name": "out", "type": "color3"}]
            socket_names = ("Red", "Green", "Blue") if "Red" in node.inputs else ("R", "G", "B")
            inputs = [
                _mtlx_serialize_input(node.inputs[socket_name], input_def["name"], input_def["type"])
                for socket_name, input_def in zip(socket_names, def_inputs)
                if socket_name in node.inputs
            ]
            return {
                "id": node.name, "name": node.name,
                "node_def": def_name, "category": "combine3",
                "type": "color3", "inputs": inputs,
                "outputs": def_outputs,
            }

        if node.bl_idname == "ShaderNodeSeparateXYZ":
            vector = node.inputs["Vector"]
            link = _first_link(vector)
            input_type = _mtlx_output_type(link.from_socket) if link else "vector3"
            if input_type == "vector2" and "Z" not in _linked_output_names(node):
                definition = _mtlx_node_def_for(
                    "separate2", "multioutput", input_type="vector2")
                if definition is None:
                    raise RuntimeError("MaterialX separate2 NodeDef is missing")
                return {
                    "id": node.name, "name": node.name,
                    "node_def": definition["name"], "category": "separate2",
                    "type": "multioutput",
                    "inputs": [_mtlx_serialize_input(
                        node.inputs["Vector"], definition["inputs"][0]["name"],
                        definition["inputs"][0]["type"])],
                    "outputs": definition["outputs"],
                }
            target_sep_type = input_type if input_type in ("color3", "vector3") else "vector3"
            definition = _mtlx_node_def_for(
                "separate3", "multioutput", input_type=target_sep_type)
            if definition is None:
                raise RuntimeError("MaterialX separate3 NodeDef is missing")
            return {
                "id": node.name, "name": node.name,
                "node_def": definition["name"], "category": "separate3",
                "type": "multioutput",
                "inputs": [_mtlx_serialize_input(
                    node.inputs["Vector"], definition["inputs"][0]["name"],
                    definition["inputs"][0]["type"])],
                "outputs": definition["outputs"],
            }

        if node.bl_idname in ("ShaderNodeSeparateColor", "ShaderNodeSeparateRGB"):
            in_socket = node.inputs.get("Color") or node.inputs.get("Image")
            link = _first_link(in_socket)
            input_type = _mtlx_output_type(link.from_socket) if link else "color3"
            if input_type not in ("color3", "vector3"):
                input_type = "color3"
            definition = _mtlx_node_def_for(
                "separate3", "multioutput", input_type=input_type)
            def_name = definition["name"] if definition else "ND_separate3_color3"
            def_outputs = definition["outputs"] if definition else [
                {"name": "outr", "type": "float"},
                {"name": "outg", "type": "float"},
                {"name": "outb", "type": "float"},
            ]
            return {
                "id": node.name, "name": node.name,
                "node_def": def_name, "category": "separate3",
                "type": "multioutput",
                "inputs": [_mtlx_serialize_input(in_socket, "in", input_type)],
                "outputs": def_outputs,
            }

        if node.bl_idname == "ShaderNodeNormalMap":
            definition = state._MTLX_NODE_DEFS.get("ND_normalmap_float") or _mtlx_node_def_for("normalmap", "vector3")
            def_name = definition["name"] if definition else "ND_normalmap_float"
            def_outputs = definition["outputs"] if definition else [{"name": "out", "type": "vector3"}]
            color_socket = node.inputs.get("Color")
            strength_socket = node.inputs.get("Strength")
            inputs = []
            if color_socket is not None:
                inputs.append(_mtlx_serialize_input(color_socket, "in", "vector3"))
            if strength_socket is not None:
                inputs.append(_mtlx_serialize_input(strength_socket, "scale", "float"))
            return {
                "id": node.name, "name": node.name,
                "node_def": def_name, "category": "normalmap",
                "type": "vector3", "inputs": inputs,
                "outputs": def_outputs,
            }

        if node.bl_idname == "ShaderNodeBump":
            definition = state._MTLX_NODE_DEFS.get("ND_bump_vector3") or _mtlx_node_def_for("bump", "vector3")
            def_name = definition["name"] if definition else "ND_bump_vector3"
            def_outputs = definition["outputs"] if definition else [{"name": "out", "type": "vector3"}]
            height_socket = node.inputs.get("Height")
            distance_socket = node.inputs.get("Distance")
            strength_socket = node.inputs.get("Strength")
            normal_socket = node.inputs.get("Normal")
            inputs = []
            if height_socket is not None:
                inputs.append(_mtlx_serialize_input(height_socket, "height", "float"))
            if distance_socket is not None:
                dist_item = _mtlx_serialize_input(distance_socket, "scale", "float")
                if not dist_item.get("connection") and strength_socket is not None and _first_link(strength_socket) is None:
                    val = float(getattr(distance_socket, "default_value", 1.0)) * float(getattr(strength_socket, "default_value", 1.0))
                    if getattr(node, "invert", False):
                        val = -val
                    dist_item["value"] = repr(val)
                inputs.append(dist_item)
            if normal_socket is not None and _first_link(normal_socket) is not None:
                inputs.append(_mtlx_serialize_input(normal_socket, "normal", "vector3"))
            return {
                "id": node.name, "name": node.name,
                "node_def": def_name, "category": "bump",
                "type": "vector3", "inputs": inputs,
                "outputs": def_outputs,
            }

        if node.bl_idname == "ShaderNodeDisplacement":
            definition = state._MTLX_NODE_DEFS.get("ND_displacement_float") or _mtlx_node_def_for("displacement", "displacementshader", "float")
            def_name = definition["name"] if definition else "ND_displacement_float"
            def_outputs = definition["outputs"] if definition else [{"name": "out", "type": "displacementshader"}]
            height_socket = node.inputs.get("Height")
            scale_socket = node.inputs.get("Scale")
            inputs = []
            if height_socket is not None:
                inputs.append(_mtlx_serialize_input(height_socket, "displacement", "float"))
            if scale_socket is not None:
                inputs.append(_mtlx_serialize_input(scale_socket, "scale", "float"))
            return {
                "id": node.name, "name": node.name,
                "node_def": def_name, "category": "displacement",
                "type": "displacementshader", "inputs": inputs,
                "outputs": def_outputs,
            }

        if node.bl_idname == "ShaderNodeMapping":
            definition = state._MTLX_NODE_DEFS.get("ND_UsdTransform2d")
            if definition is None:
                raise RuntimeError("MaterialX UsdTransform2d NodeDef is missing")
            if node.vector_type != "POINT":
                raise RuntimeError(
                    "Blender Mapping supports POINT mode for MaterialX baking")
            vector = node.inputs.get("Vector")
            vec_link = _first_link(vector)
            inputs = [
                _mtlx_serialize_input(vector, "in", "vector2")
                if vec_link is not None else
                {"name": "in", "type": "vector2"},
            ]
            rotation = node.inputs["Rotation"].default_value
            scale = node.inputs["Scale"].default_value
            location = node.inputs["Location"].default_value
            inputs.extend((
                {"name": "rotation", "type": "float",
                 "value": repr(math.degrees(float(rotation[2])))},
                {"name": "scale", "type": "vector2",
                 "value": ", ".join(repr(float(value)) for value in scale[:2])},
                {"name": "translation", "type": "vector2",
                 "value": ", ".join(repr(float(value)) for value in location[:2])},
            ))
            return {
                "id": node.name, "name": node.name,
                "node_def": definition["name"],
                "category": definition["category"],
                "type": "vector2", "inputs": inputs,
                "outputs": definition["outputs"],
            }

        if node.bl_idname == "ShaderNodeTexImage":
            image = node.image
            if image is None or image.source not in ("FILE", "TILED"):
                raise RuntimeError("Image Texture nodes need a file-backed image")
            filename = bpy.path.abspath(image.filepath)
            if image.source == "TILED":
                # UDIM: the path keeps its <UDIM> token (MaterialX uses the same one); valid when at least
                # one tile file exists
                token = "<UDIM>" if "<UDIM>" in filename.upper() else None
                tile_files = [
                    re.sub("<udim>", str(tile.number), filename, flags=re.I)
                    for tile in image.tiles] if token else []
                if not tile_files or not any(os.path.isfile(f) for f in tile_files):
                    raise RuntimeError(
                        "UDIM Image Texture has no tile files on disk: " + image.name)
                filename = re.sub("<udim>", "<UDIM>", filename, flags=re.I)
            elif not filename or not os.path.isfile(filename):
                raise RuntimeError(
                    "Save or unpack the Image Texture before baking: " +
                    (image.name if image else node.name))
            if node.interpolation not in ("Linear", "Closest", "Cubic"):
                raise RuntimeError(
                    "Image Texture interpolation '%s' is not supported" %
                    node.interpolation)
            extension_modes = {
                "REPEAT": "periodic",
                "EXTEND": "clamp",
                "CLIP": "constant",
                "MIRROR": "mirror",
            }
            extension = extension_modes.get(node.extension)
            if extension is None:
                raise RuntimeError(
                    "Image Texture extension '%s' is not supported" %
                    node.extension)
            vector = node.inputs.get("Vector")
            vector_link = _first_link(vector)
            color_space = (
                "srgb_texture"
                if image.colorspace_settings.name.lower().startswith("srgb")
                else "")
            inputs = [
                {"name": "file", "type": "filename", "value": filename,
                 "colorspace": color_space},
                {"name": "uaddressmode", "type": "string", "value": extension},
                {"name": "vaddressmode", "type": "string", "value": extension},
                {"name": "filtertype", "type": "string",
                 "value": node.interpolation.lower()},
            ]
            if vector_link is not None:
                inputs.append({
                    "name": "texcoord",
                    "type": "vector2",
                    "connection": {
                        "node": vector_link.from_node.name,
                        "output": _mtlx_output_name(vector_link.from_socket),
                        "type": _mtlx_output_type(vector_link.from_socket),
                    },
                })
            return {
                "id": node.name,
                "name": node.name,
                "node_def": "ND_image_color3",
                "category": "image",
                "type": "color3",
                "inputs": inputs,
                "outputs": [{"name": "out", "type": "color3"}],
            }

        if node.bl_idname == "ShaderNodeValToRGB":
            color_ramp = node.color_ramp
            if (color_ramp.color_mode != "RGB"
                    or color_ramp.interpolation not in (
                        "LINEAR", "EASE", "B_SPLINE", "CARDINAL", "CONSTANT")):
                raise RuntimeError(
                    "ColorRamp baking currently supports RGB color mode")
            elements = list(color_ramp.elements)
            if not elements:
                raise RuntimeError("ColorRamp has no stops")
            if len(elements) == 1:
                elements = [elements[0], elements[0]]
            if len(elements) > 10:
                raise RuntimeError(
                    "ColorRamp baking supports at most 10 color stops")
            positions = _ramp_stop_positions(elements)

            if state._MTLX_USE_HOUDINI_RAMP:
                # Houdini path: huniformramp (Houdini-only, not portable)
                inputs = [
                    {"name": "num", "type": "float", "value": str(len(elements))}
                ]
                for index, element in enumerate(elements):
                    color = ", ".join(repr(float(value)) for value in element.color[:3])
                    inputs.append({
                        "name": "value%d" % index,
                        "type": "color3",
                        "value": color,
                    })
                return {
                    "id": node.name,
                    "name": node.name,
                    "node_def": "ND_huniformramp_color3",
                    "category": "huniformramp",
                    "type": "color3",
                    "inputs": inputs,
                    "outputs": [{"name": "out", "type": "color3"}],
                }
            else:
                # Standard MaterialX ND_ramp (procedural2d node='ramp') - portable, Unreal Engine compatible
                interp_val = (
                    "2" if color_ramp.interpolation == "CONSTANT"
                    else ("1" if color_ramp.interpolation in ("EASE", "B_SPLINE", "CARDINAL")
                          else "0"))
                inputs = [
                    {"name": "type", "type": "integer", "value": "0"},
                    {"name": "interpolation", "type": "integer", "value": interp_val},
                    {"name": "num_intervals", "type": "integer", "value": str(max(2, len(elements)))},
                ]
                for index in range(10):
                    pos = positions[index] if index < len(positions) else positions[-1]
                    elem = elements[index] if index < len(elements) else elements[-1]
                    c = elem.color
                    col_str = "%s, %s, %s, %s" % (
                        repr(float(c[0])), repr(float(c[1])),
                        repr(float(c[2])), repr(float(c[3]))
                    )
                    inputs.append({
                        "name": "interval%d" % (index + 1),
                        "type": "float",
                        "value": repr(pos),
                    })
                    inputs.append({
                        "name": "color%d" % (index + 1),
                        "type": "color4",
                        "value": col_str,
                    })
                return {
                    "id": node.name,
                    "name": node.name,
                    "node_def": "ND_ramp",
                    "category": "ramp",
                    "type": "color4",
                    "inputs": inputs,
                    "outputs": [{"name": "out", "type": "color4"}],
                }

        if node.bl_idname == "ShaderNodeTexCoord":
            linked_outputs = sorted(_linked_output_names(node))
            if linked_outputs:
                for out_name in linked_outputs:
                    _mtlx_texcoord_spec(out_name)
                return _mtlx_texcoord_node_data(node, linked_outputs[0])
            return _mtlx_texcoord_node_data(node, "UV")

        if node.bl_idname == "ShaderNodeUVMap":
            linked_outputs = _linked_output_names(node)
            if linked_outputs and linked_outputs != {"UV"}:
                raise RuntimeError(
                    "Only the UV output of UV Map is supported for MaterialX")
            return {
                "id": node.name,
                "name": node.name,
                "node_def": "ND_texcoord_vector2",
                "category": "texcoord",
                "type": "vector2",
                "auto_uv": True,
                "uv_map": node.uv_map,
                "inputs": [{"name": "index", "type": "integer", "value": "0"}],
                "outputs": [{"name": "out", "type": "vector2"}],
            }

        if node.bl_idname == "ShaderNodeAttribute":
            if node.attribute_type != "GEOMETRY":
                raise RuntimeError(
                    "Attribute node: only the Geometry attribute type is "
                    "supported for MaterialX")
            linked = [
                link.from_socket for link in node.id_data.links
                if not getattr(link, "is_muted", False)
                and link.from_node == node]
            types = {_mtlx_output_type(socket) for socket in linked}
            if len(types) > 1:
                raise RuntimeError(
                    "Attribute node %s: use only one output type "
                    "(Color, Vector or Fac/Alpha)" % node.name)
            value_type = next(iter(types)) if types else "float"
            return {
                "id": node.name,
                "name": node.name,
                "node_def": "ND_geompropvalue_" + value_type,
                "category": "geompropvalue",
                "type": value_type,
                "blender_attribute": True,
                "attribute_output": linked[0].name if linked else "Fac",
                "inputs": [{"name": "geomprop", "type": "string",
                            "value": node.attribute_name}],
                "outputs": [{"name": "out", "type": value_type}],
            }

        raise RuntimeError(
            "Blender node %s is not supported for MaterialX baking" %
            node.bl_idname)

    inputs = json.loads(node.get("materialx_inputs", "[]"))
    outputs = json.loads(node.get("materialx_outputs", "[]"))
    input_data = []
    for definition in inputs:
        socket = node.inputs.get(definition["name"])
        if socket is None:
            continue
        item = {
            "name": definition["name"],
            "type": definition["type"],
        }
        link = _first_link(socket)
        if link is not None:
            item["connection"] = {
                "node": link.from_node.name,
                "output": _mtlx_output_name(link.from_socket),
                "type": _mtlx_output_type(link.from_socket),
            }
        elif definition.get("value") is not None or socket.mtlx_type in (
                "filename", "string", "float", "integer", "boolean",
                "color3", "color4", "vector2", "vector3", "vector4"):
            value = _mtlx_socket_value_string(socket)
            if socket.mtlx_type == "filename" and value:
                value = bpy.path.abspath(value)
            item["value"] = value
        if (definition.get("defaultgeomprop")
                and not item.get("connection")
                and not (definition["type"] == "vector2"
                         and definition["name"] in _MTLX_UV_INPUT_NAMES)):
            # Untouched (0) values keep the node's default geometry property
            # (position, normal, ...); non-zero user values are exported.
            try:
                if all(float(part) == 0.0 for part in _mtlx_literal_parts(
                        item.get("value", ""))):
                    continue
            except ValueError:
                pass
        if item.get("connection") or item.get("value") is not None:
            input_data.append(item)
    return {
        "id": node.name,
        "name": node.name,
        "node_def": _mtlx_canonical_node_def(node.get("materialx_node_def", "")),
        "category": node.get("materialx_category", ""),
        "type": node.get("materialx_type", ""),
        "inputs": input_data,
        "outputs": outputs,
    }


def _mtlx_canonical_node_def(name):
    """ND_standard_surface_surfaceshader_100 -> ND_standard_surface_surfaceshader
    when the unversioned (default) NodeDef exists in the libraries."""
    if not name:
        return name
    base = re.sub(r"_\d+$", "", name)
    if base != name and (base in state._MTLX_NODE_DEFS
                         or base in _MTLX_ALL_NODEDEF_NAMES):
        return base
    return name


def _mtlx_prune_unused_outputs(nodes, *roots):
    """Multi-output nodes declare only the outputs something connects to
    (like Houdini's files: a flake3d with just 'rand'). Unused extra outputs,
    e.g. flake3d's integer 'id', are dropped; if none is used all stay."""
    used = {}
    for owner in list(nodes) + [root for root in roots if root]:
        for item in owner.get("inputs", []):
            connection = item.get("connection")
            if connection:
                used.setdefault(connection["node"], set()).add(
                    connection.get("output") or "out")
    for node in nodes:
        if node.get("type") != "multioutput":
            continue
        wanted = used.get(node["id"], set())
        kept = [out for out in node.get("outputs", []) if out["name"] in wanted]
        if kept:
            node["outputs"] = kept
