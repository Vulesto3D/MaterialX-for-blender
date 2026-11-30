"""OSL way: new materials, and rebuilding imported MaterialX graphs as Script nodes."""
import re
from datetime import datetime

import bpy

from ..common import state
from ..common.nodewidth import _mtlx_apply_new_node_width
from .families import get_lib
from .mtlxgraph import layout_of
from .mtlxlib import write_log
from .nodes import _apply_script, _inner_script


class QuietOp:
    """Stands in for an operator when nodes are made outside an operator (reports go to the log)."""

    def __init__(self, log=None):
        self.log = log if log is not None else []

    def report(self, kinds, message):
        self.log.append("%s: %s" % (",".join(sorted(kinds)) if not isinstance(kinds, str) else kinds, message))


def make_script_node(context, tree, nodedef_name, location, log, op=None):
    node = tree.nodes.new("MTLX_OSL_Node")
    node.location = location
    _mtlx_apply_new_node_width(node)
    _apply_script(context, node, nodedef_name, log, op or QuietOp(log))
    return node


def _output_socket(node, output_name):
    layout = layout_of(node)["out"]
    idents = layout.get(output_name) or []
    for socket in node.outputs:
        if idents and socket.identifier == idents[0]:
            return socket
    return node.outputs[0] if len(node.outputs) else None


def _input_socket(node, input_name):
    idents = layout_of(node)["in"].get(input_name) or []
    for socket in node.inputs:
        if idents and socket.identifier == idents[0]:
            return socket
    return None


def _nums(text):
    out = []
    for part in re.split(r"[,\s]+", str(text).strip()):
        if part:
            try:
                out.append(float(part))
            except ValueError:
                out.append(0.0)
    return out


def set_input_value(node, definition, text):
    """Write a MaterialX literal into the Script/CustomGroup sockets of one NodeDef input."""
    name, kind = definition["name"], definition["type"]
    idents = layout_of(node)["in"].get(name) or []
    target = _inner_script(node) if kind in ("string", "filename") else node
    if target is None:
        return False

    def sock(index):
        if index >= len(idents):
            return None
        for socket in target.inputs:
            if socket.identifier == idents[index]:
                return socket
        return None

    main = sock(0)
    if main is None:
        return False
    nums = _nums(text) if kind not in ("string", "filename", "boolean") else []
    if kind in ("string", "filename"):
        main.default_value = str(text)
    elif kind == "boolean":
        main.default_value = 1 if str(text).strip().lower() in ("true", "1") else 0
    elif kind == "integer":
        main.default_value = int(round(nums[0])) if nums else 0
    elif kind in ("float", "angle"):
        main.default_value = nums[0] if nums else 0.0
    elif kind in ("color3", "color4"):
        nums = (nums + [0.0, 0.0, 0.0])[:3]
        main.default_value = (nums[0], nums[1], nums[2], 1.0)
        if kind == "color4":
            alpha = sock(1)
            all_nums = _nums(text)
            if alpha is not None and len(all_nums) > 3:
                alpha.default_value = all_nums[3]
    elif kind in ("vector2", "vector3", "vector4"):
        padded = (nums + [0.0, 0.0, 0.0])[:3]
        main.default_value = tuple(padded)
        if kind == "vector4":
            extra = sock(1)
            if extra is not None and len(nums) > 3:
                extra.default_value = nums[3]
    else:
        return False
    return True


def new_scaffold(context, name, surface_nodedef, log):
    """Material with a Script surface node wired to Material Output. -> (material, root)."""
    material = bpy.data.materials.new(name)
    material.use_nodes = True
    tree = material.node_tree
    tree.nodes.clear()
    root = make_script_node(context, tree, surface_nodedef, (-300, 0), log)
    output = tree.nodes.new("ShaderNodeOutputMaterial")
    output.location = (200, 0)
    socket = _output_socket(root, "out")
    if socket is not None:
        tree.links.new(socket, output.inputs["Surface"])
    tree.nodes.active = root
    root.select = True
    return material, root, output


def create_surface_material(context, surface_type, op):
    lib = get_lib()
    category = "open_pbr_surface" if surface_type == "OPENPBR" else "standard_surface"
    nd = lib.find(category, "surfaceshader")
    if nd is None:
        op.report({'ERROR'}, "No %s NodeDef in the MaterialX library" % category)
        return None
    log = [f"\n--- {datetime.now():%H:%M:%S} | create {nd.get('name')} material ---"]
    material, root, _output = new_scaffold(context, "MaterialX Material", nd.get("name"), log)
    obj = context.active_object
    if obj is not None and obj.type == "MESH":
        if obj.data.materials:
            obj.data.materials[obj.active_material_index] = material
        else:
            obj.data.materials.append(material)
    write_log(log, sync_blend=True)
    return material


def build_imported_material(context, data, definitions, depths, warnings):
    """Rebuild one imported MaterialX material (importer data) as Script nodes."""
    lib = get_lib()
    name = data["name"]
    nodes = data["nodes"]
    root_def = definitions.get(data["surface"])
    if root_def is None or root_def["name"] not in lib.nd:
        warnings.append("%s: surface NodeDef is not in the MaterialX library" % name)
        return None
    log = [f"\n--- {datetime.now():%H:%M:%S} | import {name} ---"]
    material, root, output = new_scaffold(context, "mtlx_import_tmp", root_def["name"], log)
    tree = material.node_tree
    made = {data["surface"]: root}
    rows = {}
    for key, node in nodes.items():
        if key in made:
            continue
        definition = definitions.get(key)
        if definition is None or definition["name"] not in lib.nd:
            warnings.append("%s: NodeDef '%s' not found, node skipped" % (name, node["node_def"]))
            continue
        depth = depths.get(key, 1)
        row = rows.get(depth, 0)
        rows[depth] = row + 1
        made[key] = make_script_node(
            context, tree, definition["name"], (-300 - 320 * depth, -row * 480), log)
    for key, bnode in made.items():
        definition = definitions[key]
        by_name = {item["name"]: item for item in definition["inputs"]}
        for input_name, item in nodes[key]["inputs"].items():
            spec = by_name.get(input_name)
            if spec is None:
                continue
            if "value" in item:
                text = item["value"]
                if isinstance(text, bool):
                    text = "true" if text else "false"
                elif isinstance(text, (list, tuple)):
                    text = " ".join(repr(float(v)) for v in text)
                try:
                    set_input_value(bnode, spec, text)
                except (TypeError, ValueError, AttributeError, KeyError):
                    warnings.append("%s: could not set %s.%s" % (name, bnode.name, input_name))
                continue
            source_key, output_name = item["connection"]
            source = made.get(source_key)
            dest = _input_socket(bnode, input_name)
            if source is None or dest is None:
                continue
            out = _output_socket(source, output_name)
            if out is not None:
                tree.links.new(out, dest)
    displacement = made.get(data.get("displacement"))
    if displacement is not None and len(displacement.outputs):
        tree.links.new(displacement.outputs[0], output.inputs["Displacement"])
    write_log(log, sync_blend=True)
    return material
