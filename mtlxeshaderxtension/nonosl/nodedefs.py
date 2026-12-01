"""nonosl/nodedefs"""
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
from ..common.nodewidth import _mtlx_apply_new_node_width
from ..common.state import _MTLX_ALL_NODEDEF_NAMES, _MTLX_GROUP_ITEMS, _MTLX_MENU_CLASSES, _MTLX_NODE_CLASSES, _MTLX_NODE_ITEMS
from .convert import _mtlx_node_class_id
from .families import _MTLX_DEF_FAMILY, _MTLX_FAMILIES, _MTLX_VARIANT_ITEMS, _mtlx_build_families, _mtlx_family_representative, _mtlx_family_variants, _mtlx_group_draw, _mtlx_variant_get, _mtlx_variant_items, _mtlx_variant_set
from .nodes import _mtlx_set_socket_value
from ..common import state


def _mtlx_make_node_class(node_def):
    node_def_name = node_def["name"]
    category = node_def["category"]
    inputs = tuple(dict(item) for item in node_def["inputs"])
    if category == "standard_surface":
        for item in inputs:
            if item["name"] == "base" and item["type"] == "float":
                item["value"] = "1.0"
    outputs = tuple(node_def["outputs"])

    def init(self, context):
        _mtlx_apply_new_node_width(self)
        self["materialx_node_def"] = node_def_name
        self["materialx_category"] = category
        self["materialx_type"] = node_def["type"]
        self["materialx_inputs"] = json.dumps(inputs)
        self["materialx_outputs"] = json.dumps(outputs)
        for item in inputs:
            socket = self.inputs.new("MTLXNodeSocket", item["name"])
            socket.mtlx_type = item["type"]
            if item.get("value") is not None:
                _mtlx_set_socket_value(socket, item["value"])
        for item in outputs:
            socket = self.outputs.new("MTLXNodeSocket", item["name"])
            socket.mtlx_type = item["type"]

    def draw_buttons(self, context, layout):
        current = self.get("materialx_node_def", node_def_name)
        if len(_mtlx_family_variants(current)) > 1:
            layout.prop(self, "mtlx_variant", text="")
        else:
            layout.label(text=current)

    label = category.replace("_", " ").title()
    return type(
        _mtlx_node_class_id(node_def_name),
        (bpy.types.Node,),
        {
            "bl_idname": _mtlx_node_class_id(node_def_name),
            "bl_label": label,
            "bl_icon": "NODE",
            "bl_width_max": 1000.0,
            "mtlx_node_def": node_def_name,
            "mtlx_category": category,
            "mtlx_group": node_def["group"],
            "__annotations__": {
                "mtlx_variant": bpy.props.EnumProperty(
                    name="Variant",
                    description="Type / dimension of this MaterialX node",
                    items=_mtlx_variant_items,
                    get=_mtlx_variant_get,
                    set=_mtlx_variant_set),
            },
            "poll": classmethod(
                lambda cls, tree: tree is not None and
                tree.bl_idname == "ShaderNodeTree"),
            "init": init,
            "draw_buttons": draw_buttons,
        },
    )


def _mtlx_read_node_defs(path_string):
    import xml.etree.ElementTree as ET

    raw_defs = {}
    scan_roots = _mtlx_library_scan_roots(path_string)
    for scan_root in scan_roots:
        for root, _, names in os.walk(scan_root):
            for filename in names:
                if not filename.lower().endswith(".mtlx"):
                    continue
                source_path = os.path.join(root, filename)
                try:
                    document = ET.parse(source_path).getroot()
                except (ET.ParseError, OSError):
                    continue
                for element in document:
                    if element.tag.rsplit("}", 1)[-1] != "nodedef":
                        continue
                    name = element.attrib.get("name")
                    category = element.attrib.get("node")
                    if not name or not category:
                        continue
                    _MTLX_ALL_NODEDEF_NAMES.add(name)
                    node_type = element.attrib.get("type", "")
                    inputs = []
                    outputs = []
                    for child in element:
                        tag = child.tag.rsplit("}", 1)[-1]
                        if tag not in ("input", "output"):
                            continue
                        item = {
                            "name": child.attrib.get("name", ""),
                            "type": child.attrib.get("type", "float"),
                        }
                        if not item["name"]:
                            continue
                        if tag == "input":
                            if "value" in child.attrib:
                                item["value"] = child.attrib["value"]
                            if "defaultgeomprop" in child.attrib:
                                item["defaultgeomprop"] = child.attrib[
                                    "defaultgeomprop"]
                            for attribute in (
                                    "uimin", "uimax", "uisoftmin", "uisoftmax",
                                    "enum", "enumvalues", "uiname"):
                                if attribute in child.attrib:
                                    item[attribute] = child.attrib[attribute]
                            inputs.append(item)
                        else:
                            outputs.append(item)
                    raw_defs[name] = {
                        "name": name,
                        "category": category,
                        "type": node_type,
                        "group": element.attrib.get("nodegroup", ""),
                        "inherit": element.attrib.get("inherit", ""),
                        "inputs": inputs,
                        "outputs": outputs,
                        "source": source_path,
                    }

    definitions = {}
    for name, raw in raw_defs.items():
        chain = []
        cur = raw
        seen = set()
        while cur is not None and cur["name"] not in seen:
            seen.add(cur["name"])
            chain.append(cur)
            inh = cur.get("inherit")
            cur = raw_defs.get(inh) if inh else None

        merged_in = {}
        order_in = []
        merged_out = {}
        order_out = []
        group = ""
        node_type = ""
        for node in reversed(chain):
            if node.get("group"):
                group = node["group"]
            if node.get("type"):
                node_type = node["type"]
            for inp in node["inputs"]:
                nm = inp["name"]
                if nm not in merged_in:
                    merged_in[nm] = dict(inp)
                    order_in.append(nm)
                else:
                    merged_in[nm].update(inp)
            for out in node["outputs"]:
                nm = out["name"]
                if nm not in merged_out:
                    merged_out[nm] = dict(out)
                    order_out.append(nm)
                else:
                    merged_out[nm].update(out)

        outputs = [merged_out[nm] for nm in order_out]
        if not outputs:
            continue
        if not node_type:
            node_type = outputs[0]["type"] if len(outputs) == 1 else "multioutput"
        definitions[name] = {
            "name": name,
            "category": raw["category"],
            "type": node_type,
            "group": group or "MaterialX",
            "inputs": [merged_in[nm] for nm in order_in],
            "outputs": outputs,
            "source": raw["source"],
        }
    return definitions


def _mtlx_unregister_node_defs():
    """Unregister every generated node/menu class and forget all NodeDefs."""
    for cls in reversed(_MTLX_NODE_CLASSES + _MTLX_MENU_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except (RuntimeError, ValueError):
            pass
    _MTLX_NODE_CLASSES.clear()
    _MTLX_MENU_CLASSES.clear()
    _MTLX_GROUP_ITEMS.clear()
    _MTLX_NODE_ITEMS.clear()
    state._MTLX_NODE_DEFS.clear()
    state._MTLX_CONVERT_NODE_DEFS.clear()
    _MTLX_ALL_NODEDEF_NAMES.clear()
    _MTLX_FAMILIES.clear()
    _MTLX_DEF_FAMILY.clear()
    _MTLX_VARIANT_ITEMS.clear()


def _mtlx_reload_node_defs(path_string):
    """Re-read the library folder and rebuild all MaterialX node classes."""
    if not _mtlx_read_node_defs(path_string):
        raise RuntimeError(
            "No MaterialX NodeDefs found in: %s" %
            (", ".join(_mtlx_library_scan_roots(path_string)) or "(no folder)"))
    state._MTLX_NODE_DEFS.clear()
    _MTLX_ALL_NODEDEF_NAMES.clear()
    _mtlx_unregister_node_defs()
    return _mtlx_register_node_defs(path_string)


def _mtlx_register_node_defs(path_string):
    definitions = _mtlx_read_node_defs(path_string)
    if not definitions:
        raise RuntimeError(
            "No MaterialX NodeDefs found in the configured library folders")
    state._MTLX_NODE_DEFS.update(definitions)
    state._MTLX_CONVERT_NODE_DEFS.clear()
    for definition in state._MTLX_NODE_DEFS.values():
        if definition["category"] != "convert" or len(definition["inputs"]) != 1:
            continue
        if len(definition["outputs"]) != 1:
            continue
        input_type = definition["inputs"][0]["type"]
        output_type = definition["outputs"][0]["type"]
        if input_type != output_type:
            state._MTLX_CONVERT_NODE_DEFS[(input_type, output_type)] = definition
    registered = {node_class.bl_idname for node_class in _MTLX_NODE_CLASSES}
    for node_def in sorted(definitions.values(), key=lambda item: item["name"].lower()):
        class_id = _mtlx_node_class_id(node_def["name"])
        existing = bpy.types.Node.bl_rna_get_subclass_py(class_id, None)
        if class_id in registered or existing is not None:
            continue
        node_class = _mtlx_make_node_class(node_def)
        bpy.utils.register_class(node_class)
        _MTLX_NODE_CLASSES.append(node_class)
        registered.add(class_id)
    _MTLX_NODE_ITEMS[:] = [
        (item["name"], _mtlx_node_class_id(item["name"]), item["group"])
        for item in sorted(definitions.values(), key=lambda item: item["name"].lower())
    ]
    _mtlx_build_families()
    groups = {}
    seen_families = set()
    for node_def_name, node_id, group in _MTLX_NODE_ITEMS:
        family = _MTLX_DEF_FAMILY.get(node_def_name)
        text = node_def_name
        if family is not None and len(_MTLX_FAMILIES[family]) > 1:
            if family in seen_families:
                continue
            seen_families.add(family)
            representative = _mtlx_family_representative(
                _MTLX_FAMILIES[family])
            node_def_name = representative
            node_id = _mtlx_node_class_id(representative)
            group = state._MTLX_NODE_DEFS[representative]["group"]
            text = family.replace("_", " ").title()
        groups.setdefault(group, []).append((text, node_id))
    known_groups = {item[0] for item in _MTLX_GROUP_ITEMS}
    for group, items in sorted(groups.items(), key=lambda item: item[0].lower()):
        if group in known_groups:
            continue
        menu_id = "MTLX_MT_GROUP_" + re.sub(r"[^A-Za-z0-9_]", "_", group)
        if bpy.types.Menu.bl_rna_get_subclass_py(menu_id, None) is not None:
            _MTLX_GROUP_ITEMS.append((group, menu_id))
            continue

        menu_class = type(
            menu_id,
            (bpy.types.Menu,),
            {
                "bl_idname": menu_id,
                "bl_label": group.replace("_", " ").title(),
                "draw": _mtlx_group_draw(tuple(items)),
            },
        )
        bpy.utils.register_class(menu_class)
        _MTLX_MENU_CLASSES.append(menu_class)
        _MTLX_GROUP_ITEMS.append((group, menu_id))
    return len(definitions)
