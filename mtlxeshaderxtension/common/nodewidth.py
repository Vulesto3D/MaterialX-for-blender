"""common/nodewidth"""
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


_MTLX_DEFAULT_NODE_WIDTH = 140.0


def _mtlx_is_authoring_node(node):
    return (node.bl_idname.startswith("MTLX_NODE_")
            or node.bl_idname == "MTLXMaterialOutputNode"
            or (node.bl_idname in ("MTLX_OSL_Node", "ShaderNodeScript") and "mtlx_node_def" in node))


def _mtlx_wanted_node_width(scene=None):
    scene = scene or getattr(bpy.context, "scene", None)
    settings = getattr(scene, "usdbake", None)
    if settings is None or not settings.wide_nodes:
        return _MTLX_DEFAULT_NODE_WIDTH
    return float(settings.node_width)


def _mtlx_apply_new_node_width(node):
    node.width = _mtlx_wanted_node_width()


def _mtlx_apply_node_width(self, context):
    width = _mtlx_wanted_node_width(getattr(context, "scene", None))
    trees = [material.node_tree for material in bpy.data.materials
             if material.node_tree is not None]
    trees += [group for group in bpy.data.node_groups
              if group.bl_idname == "ShaderNodeTree"]
    for tree in trees:
        for node in tree.nodes:
            if _mtlx_is_authoring_node(node):
                node.width = width
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'NODE_EDITOR':
                area.tag_redraw()
