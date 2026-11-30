"""legacy/translate"""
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
from ..common.paths import _mtlx_path_is_within, _mtlx_texture_dir
from .graphhelp import _manifest_value
from .socketmap import PRINCIPLED_SOCKET_MAP


def _mtlx_transmission_fix_enabled():
    settings = getattr(getattr(bpy.context, "scene", None), "usdbake", None)
    return bool(settings is not None and settings.transmission_uses_color)


def _mtlx_transmission_remap(inputs, category, enabled=True):
    """Principled has no transmission color: Base Color tints transmission.

    When transmission weight > 0 and a transmission_color input exists, feed
    transmission_color to Base Color instead of base_color (and drop the
    base weight multiply, which belongs to the base layer). Returns the
    same dict object when nothing changes.
    """
    if not enabled:
        return inputs
    weight_name = (
        "transmission" if category == "standard_surface"
        else "transmission_weight")
    color = inputs.get("transmission_color")
    weight = inputs.get(weight_name)
    if color is None or weight is None:
        return inputs
    if weight.get("kind") != "texture":
        try:
            amount = float(
                str(weight.get("value", "0")).replace(",", " ").split()[0])
        except (IndexError, ValueError):
            return inputs
        if amount <= 0.0:
            return inputs
    remapped = {
        name: data for name, data in inputs.items()
        if name not in ("base", "base_weight", "base_color",
                        "transmission_color")
    }
    remapped["base_color"] = color
    return remapped


def _mtlx_update_translated_values(material, previous_values, current_values, category):
    changed = [
        name for name in set(previous_values) | set(current_values)
        if previous_values.get(name) != current_values.get(name)
    ]
    if not changed:
        return False
    if _mtlx_transmission_fix_enabled():
        active_now = _mtlx_transmission_remap(
            current_values, category) is not current_values
        active_before = _mtlx_transmission_remap(
            previous_values, category) is not previous_values
        if (active_now or active_before) and (
                active_now != active_before
                or set(changed) & {"base_color", "base", "base_weight",
                                   "transmission_color"}):
            return False  # needs a full re-apply, not a direct value poke
    socket_map = PRINCIPLED_SOCKET_MAP.get(category, {})
    translated_node = next(
        (node for node in material.node_tree.nodes
         if node.get("materialx_translated_group")),
        None)
    if translated_node is None or translated_node.node_tree is None:
        return False
    group_tree = translated_node.node_tree
    principled = next(
        (node for node in group_tree.nodes
         if node.bl_idname == "ShaderNodeBsdfPrincipled"),
        None)
    if principled is None:
        return False
    if (not translated_node.get("materialx_bake_result")
            and principled.label == "Principled Bake Target"):
        return False

    updates = []
    for input_name in changed:
        data = current_values.get(input_name)
        if data is None or input_name not in previous_values:
            return False
        if input_name in ("base", "base_weight"):
            weight_node = next(
                (node for node in group_tree.nodes
                 if node.get("materialx_baked_node")
                 and node.label == "MaterialX base weight"),
                None)
            weight_socket = (
                weight_node.inputs.get("Color2") if weight_node else None)
            if weight_socket is None or weight_socket.is_linked:
                return False
            try:
                value = float(str(data["value"]).replace(",", " ").split()[0])
            except (IndexError, KeyError, TypeError, ValueError):
                return False
            updates.append((
                weight_socket, (value, value, value, 1.0)))
            continue

        socket_names = socket_map.get(input_name)
        if not socket_names:
            return False
        target = next(
            (principled.inputs.get(name) for name in socket_names
             if principled.inputs.get(name) is not None),
            None)
        if target is None:
            return False
        if target.is_linked and input_name == "base_color":
            weight_node = next(
                (link.from_node for link in target.links
                 if link.from_node.get("materialx_baked_node")
                 and link.from_node.label.lower() == "materialx base weight"),
                None)
            color_socket = (
                weight_node.inputs.get("Color1") if weight_node else None)
            if color_socket is None or color_socket.is_linked:
                return False
            target = color_socket
        if target.is_linked:
            return False
        try:
            value = _manifest_value(data["value"], data["type"], target)
        except (KeyError, TypeError, ValueError):
            return False
        updates.append((target, value))

    for socket, value in updates:
        socket.default_value = value
    return True


def _mtlx_translated_group(material, parent_nodes):
    group_nodes = [
        node for node in parent_nodes
        if node.bl_idname == "ShaderNodeGroup"
        and node.get("materialx_translated_group")
    ]
    if len(group_nodes) > 1:
        raise RuntimeError(
            "%s has multiple translated MaterialX groups" % material.name)
    if group_nodes:
        group_node = group_nodes[0]
        group_tree = group_node.node_tree
        if group_tree is None:
            raise RuntimeError(
                "%s translated MaterialX group has no node tree" % material.name)
        interface = group_tree.interface
        existing_outputs = {
            item.name
            for item in interface.items_tree
            if item.item_type == "SOCKET" and item.in_out == "OUTPUT"
        }
        for item in list(interface.items_tree):
            if (item.item_type == "SOCKET" and item.in_out == "OUTPUT"
                    and item.name == "Volume"):
                interface.remove(item)
                existing_outputs.discard(item.name)
        for name, socket_type in (
                ("Surface", "NodeSocketShader"),
                ("Displacement", "NodeSocketVector")):
            if name not in existing_outputs:
                interface.new_socket(
                    name=name, in_out='OUTPUT', socket_type=socket_type)
        return group_node, group_tree

    group_tree = bpy.data.node_groups.new(
        "TranslatedMaterialX", "ShaderNodeTree")
    group_tree["materialx_translated_group"] = True
    for name, socket_type in (
            ("Surface", "NodeSocketShader"),
            ("Displacement", "NodeSocketVector")):
        group_tree.interface.new_socket(
            name=name, in_out='OUTPUT', socket_type=socket_type)
    group_node = parent_nodes.new("ShaderNodeGroup")
    group_node.node_tree = group_tree
    group_node.label = "Translated MaterialX"
    group_node["materialx_translated_group"] = True
    group_node.location = (400, 0)
    return group_node, group_tree


_MTLX_FRESH_IMAGE_RE = re.compile(r"__[0-9a-f]{8}$")


def _mtlx_load_fresh_image(image_path):
    """Load a baked map as a brand-new image (one file, no duplicates).

    The baked file is MOVED to a unique name (so Cycles sees a new image and
    re-renders without a restart). Storage: Pack -> packed into the .blend and
    the temp file removed; File -> kept in 'mtlxtextures' next to the .blend
    (unsaved .blend: packed instead).
    """
    settings = bpy.context.scene.usdbake
    keep_dir = _mtlx_texture_dir(settings) if settings.texture_storage == 'FILE' else ""
    directory, filename = os.path.split(os.path.abspath(image_path))
    stem, extension = os.path.splitext(filename)
    stem = _MTLX_FRESH_IMAGE_RE.sub("", stem)
    fresh_path = os.path.join(
        keep_dir or directory,
        "%s__%s%s" % (stem, uuid.uuid4().hex[:8], extension))
    shutil.move(image_path, fresh_path)
    image = bpy.data.images.load(fresh_path, check_existing=False)
    if keep_dir:
        image["materialx_bake_root"] = keep_dir
        return image
    image.pack()
    try:
        os.remove(fresh_path)
    except OSError:
        pass
    image["materialx_bake_root"] = ""
    return image


def _mtlx_discard_unused_bakes(result):
    """Delete raw baked maps nothing consumed (e.g. base color while
    transmission color drives Base Color)."""
    candidates = [
        data for data in result.get("inputs", {}).values()
        if isinstance(data, dict)]
    if isinstance(result.get("displacement"), dict):
        candidates.append(result["displacement"])
    for data in candidates:
        path = data.get("path", "")
        if data.get("kind") == "texture" and path and os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass


def _mtlx_cleanup_baked_images(images, output_root):
    warnings = []
    for image in images:
        if image.name not in bpy.data.images or image.users != 0:
            continue
        image_name = image.name
        image_path = bpy.path.abspath(image.filepath) if image.filepath else ""
        image_root = image.get("materialx_bake_root", output_root)
        if image_root == "":
            image_root = None
        normalized_path = (
            os.path.normcase(os.path.abspath(image_path)) if image_path else "")
        other_image_uses_path = bool(normalized_path) and any(
            other != image and other.filepath
            and os.path.normcase(os.path.abspath(bpy.path.abspath(other.filepath)))
            == normalized_path
            for other in bpy.data.images)
        try:
            bpy.data.images.remove(image)
            if (image_path and image_root
                    and _MTLX_FRESH_IMAGE_RE.search(
                        os.path.splitext(os.path.basename(image_path))[0])
                    and _mtlx_path_is_within(image_path, image_root)
                    and not other_image_uses_path
                    and os.path.isfile(image_path)):
                os.remove(image_path)
        except (OSError, RuntimeError) as error:
            warnings.append(
                "Could not remove stale MaterialX image %s: %s" %
                (image_name, error))
    return warnings


def _mtlx_apply_bake_result(material, result):
    category = result.get("surface_category", "")
    socket_map = PRINCIPLED_SOCKET_MAP.get(category)
    if not socket_map:
        raise RuntimeError("No Principled mapping for MaterialX surface: " + category)
    baked_document = result.get("baked_mtlx") or result.get("source_mtlx", "")
    output_root = (
        os.path.dirname(os.path.abspath(baked_document))
        if baked_document else "")
    for input_name, data in result.get("inputs", {}).items():
        if data.get("kind") == "texture" and not os.path.isfile(data.get("path", "")):
            raise RuntimeError(
                "Baked MaterialX texture for '%s' is missing: %s" %
                (input_name, data.get("path", "")))
    material.use_nodes = True
    parent_tree = material.node_tree
    parent_nodes = parent_tree.nodes
    parent_links = parent_tree.links
    old_baked_images = []
    for node in list(parent_nodes):
        if node.get("materialx_baked_node") or node.get("materialx_bake_target"):
            if (node.get("materialx_baked_node")
                    and node.bl_idname == "ShaderNodeTexImage"
                    and node.image is not None):
                node.image["materialx_generated_bake"] = True
                if output_root and not node.image.get("materialx_bake_root"):
                    node.image["materialx_bake_root"] = output_root
                old_baked_images.append(node.image)
            parent_nodes.remove(node)

    output = next(
        (node for node in parent_nodes
         if node.bl_idname == "ShaderNodeOutputMaterial" and node.is_active_output),
        None)
    if output is None:
        output = parent_nodes.new("ShaderNodeOutputMaterial")
        output.location = (700, 0)
    surface_output = output.inputs.get("Surface")
    if surface_output is None:
        raise RuntimeError("Material output has no Surface socket")
    displacement_output = output.inputs.get("Displacement")
    if displacement_output is None:
        raise RuntimeError("Material output has no Displacement socket")

    translated_node, translated_tree = _mtlx_translated_group(
        material, parent_nodes)
    for node in translated_tree.nodes:
        if (node.get("materialx_baked_node")
                and node.bl_idname == "ShaderNodeTexImage"
                and node.image is not None):
            node.image["materialx_generated_bake"] = True
            if output_root and not node.image.get("materialx_bake_root"):
                node.image["materialx_bake_root"] = output_root
            old_baked_images.append(node.image)
    translated_tree.nodes.clear()
    nodes = translated_tree.nodes
    links = translated_tree.links
    group_output = nodes.new("NodeGroupOutput")
    group_output.location = (500, 0)
    principled = nodes.new("ShaderNodeBsdfPrincipled")
    principled.location = (200, 0)
    links.new(principled.outputs["BSDF"], group_output.inputs["Surface"])
    warnings = []
    row = 0
    base_weight_data = None
    uv_node = None
    displacement_data = result.get("displacement")
    if displacement_data is not None:
        displacement = nodes.new("ShaderNodeDisplacement")
        displacement.label = "MaterialX displacement"
        displacement["materialx_baked_node"] = True
        displacement.location = (200, -500)
        if displacement_data.get("kind") == "value":
            displacement.inputs["Height"].default_value = float(
                displacement_data.get("value", 0.0))
        elif displacement_data.get("kind") == "texture":
            image_path = displacement_data.get("path", "")
            if not image_path or not os.path.isfile(image_path):
                raise RuntimeError(
                    "Baked MaterialX displacement texture is missing: " +
                    image_path)
            image = _mtlx_load_fresh_image(image_path)
            image["materialx_generated_bake"] = True
            image.colorspace_settings.name = "Non-Color"
            texture = nodes.new("ShaderNodeTexImage")
            texture.image = image
            texture.label = "MaterialX baked: displacement"
            texture["materialx_baked_node"] = True
            texture.location = (-180, -500)
            if uv_node is None:
                uv_node = nodes.new("ShaderNodeUVMap")
                uv_node.uv_map = result.get("uv_map", "")
                uv_node.label = "MaterialX bake UVs"
                uv_node["materialx_baked_node"] = True
                uv_node.location = (-420, -500)
            links.new(uv_node.outputs["UV"], texture.inputs["Vector"])
            separate = nodes.new("ShaderNodeSeparateColor")
            separate.mode = "RGB"
            separate.label = "MaterialX displacement channel"
            separate["materialx_baked_node"] = True
            separate.location = (30, -500)
            links.new(texture.outputs["Color"], separate.inputs["Color"])
            links.new(separate.outputs["Red"], displacement.inputs["Height"])
        else:
            raise RuntimeError(
                "Unsupported baked MaterialX displacement data")
        displacement.inputs["Midlevel"].default_value = 0.0
        displacement.inputs["Scale"].default_value = float(
            displacement_data.get("scale", 1.0))
        links.new(
            displacement.outputs["Displacement"],
            group_output.inputs["Displacement"])

    bake_inputs = _mtlx_transmission_remap(
        result.get("inputs", {}), category,
        _mtlx_transmission_fix_enabled())
    for input_name, data in bake_inputs.items():
        if input_name in ("base", "base_weight"):
            base_weight_data = data
            continue
        socket_names = socket_map.get(input_name)
        if not socket_names:
            warnings.append("%s has no Principled socket mapping" % input_name)
            continue
        socket = next(
            (principled.inputs.get(name) for name in socket_names
             if principled.inputs.get(name) is not None),
            None)
        if socket is None:
            warnings.append("%s has no matching Principled socket" % input_name)
            continue
        for link in list(socket.links):
            links.remove(link)
        if data.get("kind") == "value":
            try:
                value = _manifest_value(data["value"], data["type"], socket)
                socket.default_value = value
            except (TypeError, ValueError) as error:
                warnings.append("%s value could not be applied: %s" %
                                (input_name, error))
            continue

        image_path = data.get("path", "")
        if not image_path or not os.path.isfile(image_path):
            raise RuntimeError(
                "Baked MaterialX texture for '%s' is missing: %s" %
                (input_name, image_path))
        image = _mtlx_load_fresh_image(image_path)
        image["materialx_generated_bake"] = True
        value_type = data.get("type", "")
        colorspace = str(data.get("colorspace", "")).lower()
        image.colorspace_settings.name = (
            "sRGB" if colorspace.startswith(("srgb", "g22"))
            or value_type in ("color3", "color4") else "Non-Color")
        texture = nodes.new("ShaderNodeTexImage")
        texture.image = image
        texture.label = "MaterialX baked: " + input_name
        texture["materialx_baked_node"] = True
        texture.location = (-180, -row * 180)
        row += 1
        if uv_node is None:
            uv_node = nodes.new("ShaderNodeUVMap")
            uv_node.uv_map = result.get("uv_map", "")
            uv_node.label = "MaterialX bake UVs"
            uv_node["materialx_baked_node"] = True
            uv_node.location = (-420, texture.location.y)
        links.new(uv_node.outputs["UV"], texture.inputs["Vector"])
        if socket.type == "VALUE":
            separate = nodes.new("ShaderNodeSeparateColor")
            separate.mode = "RGB"
            separate.label = "MaterialX baked channel"
            separate["materialx_baked_node"] = True
            separate.location = (30, texture.location.y)
            links.new(texture.outputs["Color"], separate.inputs["Color"])
            links.new(separate.outputs["Red"], socket)
        elif "normal" in input_name.lower():
            normal_map = nodes.new("ShaderNodeNormalMap")
            normal_map.label = "MaterialX baked normal"
            normal_map["materialx_baked_node"] = True
            normal_map.location = (30, texture.location.y)
            links.new(texture.outputs["Color"], normal_map.inputs["Color"])
            links.new(normal_map.outputs["Normal"], socket)
        else:
            links.new(texture.outputs["Color"], socket)
        if not socket.is_linked:
            raise RuntimeError("Baked MaterialX input did not reconnect: " + input_name)

    for input_name, info in (result.get("direct_attributes") or {}).items():
        socket_names = socket_map.get(input_name)
        socket = next(
            (principled.inputs.get(name) for name in (socket_names or ())
             if principled.inputs.get(name) is not None), None)
        if socket is None:
            warnings.append(
                "%s has no Principled socket for its Attribute node" %
                input_name)
            continue
        for link in list(socket.links):
            links.remove(link)
        attribute = nodes.new("ShaderNodeAttribute")
        attribute.attribute_type = "GEOMETRY"
        attribute.attribute_name = info.get("attribute", "")
        attribute.label = "MaterialX attribute: " + input_name
        attribute["materialx_baked_node"] = True
        attribute.location = (-180, -row * 180)
        row += 1
        output_name = info.get("output", "Fac")
        if socket.type == "VALUE" and output_name in ("Color", "Vector"):
            output_name = "Fac"
        links.new(attribute.outputs[output_name], socket)
    for input_name in result.get("attribute_warnings") or []:
        warnings.append(
            "%s depends on an Attribute node; the bake can't read mesh "
            "attributes, so the attribute counts as 0 there" % input_name)

    if base_weight_data is not None:
        base_socket = principled.inputs.get("Base Color")
        if base_socket is not None:
            weight_output = None
            weight_value = None
            if base_weight_data.get("kind") == "texture":
                image_path = base_weight_data.get("path", "")
                if not image_path or not os.path.isfile(image_path):
                    raise RuntimeError("Baked MaterialX base-weight texture is missing: " + image_path)
                image = _mtlx_load_fresh_image(image_path)
                image["materialx_generated_bake"] = True
                image.colorspace_settings.name = "Non-Color"
                texture = nodes.new("ShaderNodeTexImage")
                texture.image = image
                texture.label = "MaterialX baked: base weight"
                texture["materialx_baked_node"] = True
                texture.location = (-180, -row * 180)
                if uv_node is None:
                    uv_node = nodes.new("ShaderNodeUVMap")
                    uv_node.uv_map = result.get("uv_map", "")
                    uv_node.label = "MaterialX bake UVs"
                    uv_node["materialx_baked_node"] = True
                    uv_node.location = (-420, texture.location.y)
                links.new(uv_node.outputs["UV"], texture.inputs["Vector"])
                weight_output = texture.outputs["Color"]
            else:
                try:
                    weight_value = float(
                        str(base_weight_data.get("value", "1")).replace(",", " ").split()[0])
                except (IndexError, ValueError):
                    raise RuntimeError("Invalid MaterialX base weight value")

            multiply = nodes.new("ShaderNodeMixRGB")
            multiply.blend_type = "MULTIPLY"
            multiply.inputs["Fac"].default_value = 1.0
            multiply.label = "MaterialX base weight"
            multiply["materialx_baked_node"] = True
            multiply.location = (30, -row * 180)
            existing = next((link for link in base_socket.links), None)
            if existing is not None:
                color_output = existing.from_socket
                links.remove(existing)
                links.new(color_output, multiply.inputs["Color1"])
            else:
                multiply.inputs["Color1"].default_value = base_socket.default_value
            if weight_output is not None:
                links.new(weight_output, multiply.inputs["Color2"])
            else:
                multiply.inputs["Color2"].default_value = (
                    weight_value, weight_value, weight_value, 1.0)
            links.new(multiply.outputs["Color"], base_socket)

    for link in list(surface_output.links):
        parent_links.remove(link)
    parent_links.new(translated_node.outputs["Surface"], surface_output)
    for link in list(displacement_output.links):
        parent_links.remove(link)
    parent_links.new(
        translated_node.outputs["Displacement"], displacement_output)
    translated_node["materialx_bake_result"] = True
    warnings.extend(_mtlx_cleanup_baked_images(old_baked_images, output_root))
    _mtlx_discard_unused_bakes(result)
    return warnings
