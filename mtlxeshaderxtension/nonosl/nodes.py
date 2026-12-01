"""nonosl/nodes"""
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
from ..common.nodewidth import _mtlx_apply_new_node_width
from ..common.state import _MTLX_RANGE_CLAMPING
from .convert import _mtlx_has_compatible_node
from .socketmap import PRINCIPLED_SOCKET_MAP
from ..common import state


_MTLX_SURFACE_CATEGORIES = {"standard_surface", "open_pbr_surface"}


_MTLX_FALLBACK_INPUT_RANGES = {
    ("standard_surface", "diffuse_roughness"): (0.0, 1.0),
    ("standard_surface", "specular_roughness"): (0.0, 1.0),
    ("standard_surface", "sheen_roughness"): (0.0, 1.0),
    ("standard_surface", "coat_roughness"): (0.0, 1.0),
    ("open_pbr_surface", "base_diffuse_roughness"): (0.0, 1.0),
    ("open_pbr_surface", "specular_roughness"): (0.0, 1.0),
    ("open_pbr_surface", "fuzz_roughness"): (0.0, 1.0),
    ("open_pbr_surface", "coat_roughness"): (0.0, 1.0),
}


def _mtlx_float_input_range(socket):
    if socket.mtlx_type != "float":
        return None
    node = socket.node
    category = node.get("materialx_category", "")
    if category not in _MTLX_SURFACE_CATEGORIES:
        return None
    try:
        inputs = json.loads(node.get("materialx_inputs", "[]"))
    except (TypeError, ValueError):
        inputs = []
    definition = next(
        (item for item in inputs if item.get("name") == socket.name),
        None)
    if definition is not None:
        lower = definition.get("uimin")
        upper = definition.get("uimax")
        if lower is not None or upper is not None:
            try:
                lower_values = _mtlx_literal_parts(lower) if lower is not None else []
                upper_values = _mtlx_literal_parts(upper) if upper is not None else []
                return (
                    float(lower_values[0]) if lower_values else None,
                    float(upper_values[0]) if upper_values else None,
                )
            except (IndexError, ValueError):
                return None
    return _MTLX_FALLBACK_INPUT_RANGES.get((category, socket.name))


def _mtlx_clamp_float(value, value_range):
    if value_range is None:
        return value
    lower, upper = value_range
    if lower is not None:
        value = max(value, lower)
    if upper is not None:
        value = min(value, upper)
    return value


def _mtlx_float_value_update(socket, context):
    value_range = _mtlx_float_input_range(socket)
    if value_range is None:
        return
    pointer = socket.as_pointer()
    if pointer in _MTLX_RANGE_CLAMPING:
        return
    value = float(socket.float_value)
    clamped = _mtlx_clamp_float(value, value_range)
    if clamped == value:
        return
    _MTLX_RANGE_CLAMPING.add(pointer)
    try:
        socket.float_value = clamped
    finally:
        _MTLX_RANGE_CLAMPING.discard(pointer)


def _mtlx_bounded_float_get(socket):
    return min(max(float(socket.float_value), 0.0), 1.0)


def _mtlx_bounded_float_set(socket, value):
    socket.float_value = min(max(float(value), 0.0), 1.0)


def _mtlx_socket_definition(socket):
    try:
        node = socket.node
    except (AttributeError, RuntimeError):
        return None
    definition = state._MTLX_NODE_DEFS.get(node.get("materialx_node_def", ""))
    if definition is None:
        return None
    return next(
        (item for item in definition["inputs"] if item["name"] == socket.name),
        None)


def _mtlx_enum_items(definition):
    """[(int value, label)] when the NodeDef documents an integer menu."""
    if (not definition or definition.get("type") != "integer"
            or not definition.get("enum")):
        return []
    names = [part.strip() for part in definition["enum"].split(",")
             if part.strip()]
    values = list(range(len(names)))
    raw = definition.get("enumvalues")
    if raw:
        try:
            parsed = [int(float(part)) for part in raw.split(",")]
            if len(parsed) == len(names):
                values = parsed
        except ValueError:
            pass
    return list(zip(values, names))


def _mtlx_int_value_update(self, context):
    items = _mtlx_enum_items(_mtlx_socket_definition(self))
    if not items:
        return
    values = [value for value, _ in items]
    if self.int_value not in values:
        self.int_value = min(values, key=lambda v: abs(v - self.int_value))


_MTLX_EXTRA_SUPPORTED_INPUTS = {"base", "base_weight", "transmission_color"}


def _mtlx_input_is_unsupported(socket):
    """Surface inputs Blender's Principled shader has no equivalent for."""
    category = socket.node.get("materialx_category", "")
    mapping = PRINCIPLED_SOCKET_MAP.get(category)
    if mapping is None:
        return False
    return (socket.name not in mapping
            and socket.name not in _MTLX_EXTRA_SUPPORTED_INPUTS)


class MTLXNodeSocket(bpy.types.NodeSocket):
    bl_idname = "MTLXNodeSocket"
    bl_label = "MaterialX Socket"

    mtlx_type: bpy.props.StringProperty(options={'HIDDEN'})
    float_value: bpy.props.FloatProperty(
        name="Value", update=_mtlx_float_value_update)
    bounded_float_value: bpy.props.FloatProperty(
        name="Value", min=0.0, max=1.0,
        get=_mtlx_bounded_float_get, set=_mtlx_bounded_float_set)
    int_value: bpy.props.IntProperty(
        name="Value", update=_mtlx_int_value_update)
    bool_value: bpy.props.BoolProperty(name="Value")
    color3_value: bpy.props.FloatVectorProperty(name="Value", size=3, subtype='COLOR')
    color4_value: bpy.props.FloatVectorProperty(name="Value", size=4, subtype='COLOR')
    vector_value: bpy.props.FloatVectorProperty(name="Value", size=4)
    value_multiplier: bpy.props.FloatProperty(
        name="Multiplier", default=1.0,
        description="Scale every component of this MaterialX input")
    string_value: bpy.props.StringProperty(name="Value")

    def draw(self, context, layout, node, text):
        if self.is_output or self.is_linked:
            layout.label(text=text)
            return
        value_type = self.mtlx_type
        multi = value_type in (
            "color3", "color4", "vector2", "vector3", "vector4")
        container = layout.column(align=True) if multi else layout
        scene_settings = getattr(context.scene, "usdbake", None)
        if (scene_settings is not None and scene_settings.lock_unsupported
                and _mtlx_input_is_unsupported(self)):
            container.enabled = False  # greyed out, still exported
        row = container.row(align=True)
        if value_type == "boolean":
            row.prop(self, "bool_value", text=text)
        elif value_type == "integer":
            definition = _mtlx_socket_definition(self)
            enum_items = _mtlx_enum_items(definition)
            if enum_items:
                # Menu-like input: limited to the documented values and
                # labelled with what the current value means.
                current = dict(enum_items).get(self.int_value, "?")
                row.prop(
                    self, "int_value",
                    text="%s: %s" % (
                        definition.get("uiname") or text, current))
            else:
                row.prop(self, "int_value", text=text)
        elif value_type == "float":
            property_name = "float_value"
            if _mtlx_float_input_range(self) == (0.0, 1.0):
                property_name = "bounded_float_value"
            row.prop(self, property_name, text=text)
        elif value_type.startswith("vector"):
            for index in range(int(value_type[-1])):
                row.prop(
                    self, "vector_value", index=index,
                    text=text if index == 0 else "")
        elif value_type in ("color3", "color4"):
            row.prop(
                self, "color3_value" if value_type == "color3"
                else "color4_value", text=text)
        else:
            row.prop(self, "string_value", text=text)
        # "+" only where at least one node can actually feed this type.
        if _mtlx_has_compatible_node(value_type):
            operator = row.operator(
                "mtlx.add_compatible_node", text="", icon='ADD')
            operator.target_node = node.name
            operator.target_socket = self.identifier
        if multi:
            # Own full-width row so it is never clipped, on every
            # multi-component input (colors and vector2/3/4).
            container.prop(self, "value_multiplier", text="Multiplier")

    def draw_color(self, context, node):
        if self.mtlx_type in ("color3", "color4"):
            return (0.8, 0.35, 0.08, 1.0)
        if self.mtlx_type in ("surfaceshader", "displacementshader", "volumeshader"):
            return (0.45, 0.12, 0.65, 1.0)
        return (0.35, 0.5, 0.65, 1.0)


def _mtlx_literal_parts(value):
    return [part.strip() for part in str(value).replace(",", " ").split()]


def _mtlx_set_socket_value(socket, value):
    if socket.mtlx_type == "boolean":
        socket.bool_value = str(value).strip().lower() in ("true", "1")
    elif socket.mtlx_type == "integer":
        socket.int_value = int(float(value))
    elif socket.mtlx_type == "float":
        socket.float_value = float(value)
        value_range = _mtlx_float_input_range(socket)
        if value_range is not None:
            socket.float_value = _mtlx_clamp_float(
                socket.float_value, value_range)
    elif socket.mtlx_type in ("color3", "color4", "vector2", "vector3", "vector4"):
        values = [float(part) for part in _mtlx_literal_parts(value)]
        if values:
            size = {"color3": 3, "vector2": 2, "vector3": 3}.get(
                socket.mtlx_type, 4)
            values = (values + [1.0] * size)[:size]
            if socket.mtlx_type == "color3":
                socket.color3_value = tuple(values)
            elif socket.mtlx_type == "color4":
                socket.color4_value = tuple(values)
            else:
                socket.vector_value = tuple(values + [1.0] * (4 - len(values)))
    else:
        socket.string_value = str(value)


def _mtlx_socket_value_string(socket):
    if hasattr(socket, "mtlx_value_string"):  # OSL way: Script node input
        return socket.mtlx_value_string()
    value_type = socket.mtlx_type
    if value_type == "boolean":
        return "true" if socket.bool_value else "false"
    if value_type == "integer":
        return str(socket.int_value)
    if value_type == "float":
        value = socket.float_value
        value_range = _mtlx_float_input_range(socket)
        if value_range is not None:
            value = _mtlx_clamp_float(value, value_range)
        return repr(value)
    if value_type in ("color3", "color4", "vector2", "vector3", "vector4"):
        size = {"color3": 3, "vector2": 2, "vector3": 3}.get(value_type, 4)
        values = (
            socket.color3_value if value_type == "color3" else
            socket.color4_value if value_type == "color4" else
            socket.vector_value[:size]
        )
        values = [float(value) * socket.value_multiplier for value in values]
        return ", ".join(repr(float(value)) for value in values)
    return socket.string_value


class MTLXMaterialOutputNode(bpy.types.Node):
    bl_idname = "MTLXMaterialOutputNode"
    bl_label = "MaterialX Output"
    bl_icon = "NODE"
    bl_width_max = 1000.0

    @classmethod
    def poll(cls, tree):
        return tree is not None and tree.bl_idname == "ShaderNodeTree"

    def init(self, context):
        _mtlx_apply_new_node_width(self)
        for name, value_type in (
                ("Surface", "surfaceshader"),
                ("Displacement", "displacementshader")):
            socket = self.inputs.new("MTLXNodeSocket", name)
            socket.mtlx_type = value_type
            socket.link_limit = 1

    def draw_buttons(self, context, layout):
        layout.label(text="Bake uses the connected Surface")
