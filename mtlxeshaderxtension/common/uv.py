"""common/uv"""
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


_MTLX_UV_ATTRIBUTE_NAMES = ("uv_map", "uvmap", "uv", "st", "texcoord", "map1")


def _mtlx_ensure_uv_layer(mesh, preferred=""):
    """Make sure `mesh` has a real UV map.

    A mesh can carry its UVs only as a plain attribute (e.g. 'uv_map' on the
    point or face domain, or a 3D float vector) so mesh.uv_layers is empty.
    That attribute is converted in place into a UV map with the same name.
    Returns True when the mesh has a UV map afterwards.
    """
    if preferred and preferred in mesh.uv_layers:
        return True
    if mesh.uv_layers and not preferred:
        return True
    attributes = [
        attribute for attribute in mesh.attributes
        if attribute.data_type in ('FLOAT2', 'FLOAT_VECTOR')
        and attribute.domain in ('CORNER', 'POINT', 'FACE')
        and not attribute.name.startswith(".")
        and attribute.name not in mesh.uv_layers
        and attribute.name not in ("position", "sharp_face", "normal")
    ]
    chosen = None
    if preferred:
        chosen = next(
            (a for a in attributes if a.name == preferred), None)
    if chosen is None and not mesh.uv_layers:
        for wanted in _MTLX_UV_ATTRIBUTE_NAMES:
            chosen = next(
                (a for a in attributes if a.name.lower() == wanted), None)
            if chosen is not None:
                break
        if chosen is None:
            chosen = next(
                (a for a in attributes if "uv" in a.name.lower()), None)
    if chosen is None:
        return bool(mesh.uv_layers)

    components = 2 if chosen.data_type == 'FLOAT2' else 3
    flat = [0.0] * (len(chosen.data) * components)
    chosen.data.foreach_get("vector", flat)
    loop_count = len(mesh.loops)
    uv_flat = [0.0] * (loop_count * 2)
    if chosen.domain == 'CORNER':
        for loop in range(loop_count):
            uv_flat[2 * loop] = flat[components * loop]
            uv_flat[2 * loop + 1] = flat[components * loop + 1]
    elif chosen.domain == 'POINT':
        vertex_index = [0] * loop_count
        mesh.loops.foreach_get("vertex_index", vertex_index)
        for loop, vertex in enumerate(vertex_index):
            uv_flat[2 * loop] = flat[components * vertex]
            uv_flat[2 * loop + 1] = flat[components * vertex + 1]
    else:  # FACE
        for polygon in mesh.polygons:
            base = components * polygon.index
            for loop in range(
                    polygon.loop_start, polygon.loop_start + polygon.loop_total):
                uv_flat[2 * loop] = flat[base]
                uv_flat[2 * loop + 1] = flat[base + 1]
    name = chosen.name
    mesh.attributes.remove(chosen)
    layer = mesh.uv_layers.new(name=name)
    layer.data.foreach_set("uv", uv_flat)
    mesh.update()
    print("MaterialX: converted attribute '%s' on %s into a UV map" % (
        name, mesh.name))
    return True


def _mtlx_wanted_uv_name(material):
    """UV map name the material's UV Map nodes ask for ('' = default)."""
    tree = getattr(material, "node_tree", None)
    if tree is None:
        return ""
    for node in tree.nodes:
        if node.bl_idname == "ShaderNodeUVMap" and node.uv_map:
            return node.uv_map
    return ""


def _mtlx_resolve_uv_name(mesh, wanted="", convert=True):
    """The ONE UV map name used by the viewport bake AND the export.

    Wanted name first (converting a same-named attribute if needed), then the
    active UV map, then the first UV map, then a converted default attribute.
    Returns '' when the mesh has no UVs at all.
    """
    if wanted:
        if mesh.uv_layers.get(wanted) is None and convert:
            _mtlx_ensure_uv_layer(mesh, wanted)
        if mesh.uv_layers.get(wanted) is not None:
            return wanted
        print("MaterialX: UV map '%s' not on %s, using the active UV map" % (
            wanted, mesh.name))
    if mesh.uv_layers.active is not None:
        return mesh.uv_layers.active.name
    if mesh.uv_layers:
        return mesh.uv_layers[0].name
    if convert and _mtlx_ensure_uv_layer(mesh) and mesh.uv_layers:
        return mesh.uv_layers[0].name
    return ""


def _mtlx_request_uv_name(request, mesh, wanted="", convert=True):
    """UV map for a bake request: named UV Map node, else the UV map whose
    index a MaterialX texcoord node asks for, else the usual fallback."""
    name = request.get("uv_map") or ""
    if not name and request.get("texcoord_index") is not None:
        index = request["texcoord_index"]
        if 0 <= index < len(mesh.uv_layers):
            return mesh.uv_layers[index].name
        print("MaterialX: texcoord index %d but %s has %d UV maps" % (
            index, mesh.name, len(mesh.uv_layers)))
    return _mtlx_resolve_uv_name(mesh, name or wanted, convert)


def _uv_layer_is_populated(uv_layer, loop_count):
    if uv_layer is None or loop_count <= 0:
        return True
    flat = [0.0] * (loop_count * 2)
    uv_layer.data.foreach_get("uv", flat)
    return any(abs(value) > 1e-7 for value in flat)


def _project_box_uvs(mesh, uv_layer):
    """Pure-Python cubic/box UV projection normalized to [0, 1]."""
    loop_count = len(mesh.loops)
    if loop_count == 0 or len(mesh.vertices) == 0:
        return
    xs = [v.co[0] for v in mesh.vertices]
    ys = [v.co[1] for v in mesh.vertices]
    zs = [v.co[2] for v in mesh.vertices]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    min_z, max_z = min(zs), max(zs)
    span_x = (max_x - min_x) or 1.0
    span_y = (max_y - min_y) or 1.0
    span_z = (max_z - min_z) or 1.0

    uv_flat = [0.0] * (loop_count * 2)
    for poly in mesh.polygons:
        nx, ny, nz = (abs(c) for c in poly.normal)
        start = poly.loop_start
        end = start + poly.loop_total
        for loop_idx in range(start, end):
            co = mesh.vertices[mesh.loops[loop_idx].vertex_index].co
            if nx >= ny and nx >= nz:
                u = (co[1] - min_y) / span_y
                v = (co[2] - min_z) / span_z
            elif ny >= nx and ny >= nz:
                u = (co[0] - min_x) / span_x
                v = (co[2] - min_z) / span_z
            else:
                u = (co[0] - min_x) / span_x
                v = (co[1] - min_y) / span_y
            uv_flat[2 * loop_idx] = u
            uv_flat[2 * loop_idx + 1] = v
    uv_layer.data.foreach_set("uv", uv_flat)


def _mtlx_create_missing_uv(context, obj):
    """Create a UV map on `obj.data` if the mesh has no UV layers."""
    mesh = getattr(obj, "data", None)
    if mesh is None or getattr(obj, "type", "") != "MESH":
        return False
    if mesh.uv_layers:
        return False
    if not len(mesh.polygons) or not len(mesh.loops):
        return False

    layer = mesh.uv_layers.new(name="UVMap")
    mesh.uv_layers.active = layer
    layer.active_render = True

    projected = False
    view_layer = getattr(context, "view_layer", None)
    if (view_layer is not None
            and obj.name in view_layer.objects
            and not getattr(obj, "hide_viewport", False)):
        prev_active = view_layer.objects.active
        prev_mode = getattr(prev_active, "mode", "OBJECT") if prev_active else "OBJECT"
        prev_selected = [
            item for item in getattr(context, "selected_objects", ())
            if item is not None
        ]
        try:
            if prev_active is not None and prev_mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            for item in list(getattr(context, "selected_objects", ())):
                item.select_set(False)
            obj.select_set(True)
            view_layer.objects.active = obj
            bpy.ops.object.mode_set(mode="EDIT")
            bpy.ops.mesh.select_all(action="SELECT")
            bpy.ops.uv.smart_project(
                angle_limit=math.radians(66.0),
                island_margin=0.02,
            )
            bpy.ops.object.mode_set(mode="OBJECT")
            current_layer = mesh.uv_layers.active or (mesh.uv_layers[-1] if mesh.uv_layers else None)
            projected = _uv_layer_is_populated(current_layer, len(mesh.loops))
        except (RuntimeError, TypeError, AttributeError):
            projected = False
        finally:
            try:
                if (view_layer.objects.active is not None
                        and getattr(view_layer.objects.active, "mode", "OBJECT") != "OBJECT"):
                    bpy.ops.object.mode_set(mode="OBJECT")
            except (RuntimeError, AttributeError):
                pass
            for item in list(getattr(context, "selected_objects", ())):
                try:
                    item.select_set(False)
                except (RuntimeError, ReferenceError, AttributeError):
                    pass
            for item in prev_selected:
                try:
                    item.select_set(True)
                except (RuntimeError, ReferenceError, AttributeError):
                    pass
            try:
                view_layer.objects.active = prev_active
                if prev_active is not None and prev_mode != "OBJECT":
                    bpy.ops.object.mode_set(mode=prev_mode)
            except (RuntimeError, ReferenceError, AttributeError):
                pass

    if not projected:
        current_layer = mesh.uv_layers.active or (mesh.uv_layers[-1] if mesh.uv_layers else None)
        if current_layer is not None:
            _project_box_uvs(mesh, current_layer)
    mesh.update()
    print("MaterialX: created missing UV map '%s' on %s" % (layer.name, mesh.name))
    return True

