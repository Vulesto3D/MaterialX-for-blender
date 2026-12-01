"""nonosl/roots"""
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


def _mtlx_follow_link(link):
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


def _mtlx_find_active_material(context):
    material = getattr(context, "material", None)
    if material is not None:
        return material
    obj = context.active_object
    if obj is not None and obj.type == "MESH":
        return obj.active_material
    return None


def _mtlx_surface_roots(material):
    if not material.use_nodes or material.node_tree is None:
        return []
    return [
        node for node in material.node_tree.nodes
        if node.get("materialx_type") == "surfaceshader"
    ]


def _mtlx_selected_surface_root(material):
    roots = _mtlx_surface_roots(material)
    if not roots:
        return None
    outputs = [
        node for node in material.node_tree.nodes
        if node.bl_idname == "MTLXMaterialOutputNode"
    ]
    if len(outputs) > 1:
        raise RuntimeError(
            "%s has multiple MaterialX Output nodes; keep one output node" %
            material.name)
    if outputs:
        surface = outputs[0].inputs.get("Surface")
        links = [item for item in (_mtlx_follow_link(l) for l in surface.links) if item] if surface is not None else []
        if len(links) > 1:
            raise RuntimeError(
                "%s MaterialX Output.Surface must have one connection" %
                material.name)
        if links:
            root = links[0].from_node
            if root not in roots:
                raise RuntimeError(
                    "%s MaterialX Output.Surface must connect directly to a "
                    "MaterialX surface node" % material.name)
            return root
    if len(roots) == 1:
        return roots[0]
    raise RuntimeError(
        "%s has multiple MaterialX surfaces; connect the one to bake to "
        "MaterialX Output.Surface" % material.name)


def _mtlx_selected_displacement_root(material):
    outputs = [
        node for node in material.node_tree.nodes
        if node.bl_idname == "MTLXMaterialOutputNode"
    ]
    if len(outputs) > 1:
        raise RuntimeError(
            "%s has multiple MaterialX Output nodes; keep one output node" %
            material.name)
    if not outputs:
        return None
    displacement = outputs[0].inputs.get("Displacement")
    links = [item for item in (_mtlx_follow_link(l) for l in displacement.links) if item] if displacement is not None else []
    if len(links) > 1:
        raise RuntimeError(
            "%s MaterialX Output.Displacement must have one connection" %
            material.name)
    if not links:
        return None
    root = links[0].from_node
    if root.get("materialx_type") != "displacementshader":
        raise RuntimeError(
            "%s MaterialX Output.Displacement must connect directly to a "
            "MaterialX displacement shader" % material.name)
    return root


def _mtlx_scene_materials(scene):
    materials = {}
    for obj in scene.objects:
        for slot in obj.material_slots:
            material = slot.material
            if material is None or material.as_pointer() in materials:
                continue
            if _mtlx_surface_roots(material):
                materials[material.as_pointer()] = material
    return sorted(materials.values(), key=lambda material: material.name.lower())


def _mtlx_linked_nodes(root_node):
    real_root = getattr(root_node, "real", root_node)
    tree = real_root.id_data
    found = {}

    def visit(node):
        if node is None or node.name in found:
            return
        found[node.name] = node
        for socket in node.inputs:
            for raw_link in socket.links:
                link = _mtlx_follow_link(raw_link)
                if link is not None:
                    visit(link.from_node)

    visit(real_root)
    from ..osl.mtlxgraph import wrap_node
    return [wrap_node(node) for node in tree.nodes
            if node.name in found and node.name != real_root.name
            and getattr(node, "bl_idname", "") != "NodeReroute"]

