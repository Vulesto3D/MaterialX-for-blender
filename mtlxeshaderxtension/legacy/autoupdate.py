"""legacy/autoupdate"""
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
from ..common.state import _MTLX_AUTO_UPDATE_DEBOUNCE, _MTLX_AUTO_UPDATE_QUEUE, _MTLX_GRAPH_FINGERPRINTS, _MTLX_GRAPH_STATES
from .graph_state import _mtlx_material_graph_state
from .roots import _mtlx_scene_materials, _mtlx_surface_roots
from .translate import _mtlx_update_translated_values
from ..common import state
from ..common.mode import node_mode


def _mtlx_auto_update_poll():
    if node_mode() != "LEGACY":
        return 0.5  # new (OSL) way: nothing to translate or bake
    scene_for_material = {}
    for scene in bpy.data.scenes:
        for material in _mtlx_scene_materials(scene):
            scene_for_material.setdefault(material.as_pointer(), scene)
    fallback_scene = getattr(bpy.context, "scene", None)
    now = time.monotonic()

    for material in bpy.data.materials:
        if (not material.use_nodes or material.node_tree is None
                or not any(node.get("materialx_translated_group")
                           for node in material.node_tree.nodes)):
            continue
        if not _mtlx_surface_roots(material):
            continue
        scene = scene_for_material.get(material.as_pointer(), fallback_scene)
        if scene is None or not hasattr(scene, "usdbake"):
            continue
        settings = scene.usdbake
        key = material.as_pointer()
        if not settings.auto_update_materialx:
            _MTLX_AUTO_UPDATE_QUEUE.pop(key, None)
            continue
        try:
            state = _mtlx_material_graph_state(
                material, settings, frame_value=scene.frame_current)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
            settings.status = "Auto update skipped: %s" % error
            continue

        fingerprint = state["fingerprint"]
        previous_state = _MTLX_GRAPH_STATES.get(key)
        if previous_state is None:
            _MTLX_GRAPH_STATES[key] = state
            _MTLX_GRAPH_FINGERPRINTS[key] = fingerprint
            continue
        if fingerprint == previous_state["fingerprint"]:
            continue
        if (state["bake_fingerprint"] == previous_state["bake_fingerprint"]
                and state["root_values"] != previous_state["root_values"]):
            queued = _MTLX_AUTO_UPDATE_QUEUE.get(key)
            if queued is None or queued.get("value_update"):
                old_values = (
                    queued["previous_values"]
                    if queued is not None else previous_state["root_values"])
                if state._MTLX_BAKE_RUNNING:
                    _MTLX_AUTO_UPDATE_QUEUE[key] = {
                        "material_name": material.name,
                        "scene_name": scene.name,
                        "fingerprint": fingerprint,
                        "changed_at": now,
                        "value_update": True,
                        "previous_values": old_values,
                        "root_values": state["root_values"],
                        "category": state["category"],
                    }
                    _MTLX_GRAPH_STATES[key] = state
                    _MTLX_GRAPH_FINGERPRINTS[key] = fingerprint
                    continue
                if _mtlx_update_translated_values(
                        material, old_values,
                        state["root_values"], state["category"]):
                    _MTLX_GRAPH_STATES[key] = state
                    _MTLX_GRAPH_FINGERPRINTS[key] = fingerprint
                    _MTLX_AUTO_UPDATE_QUEUE.pop(key, None)
                    settings.status = (
                        "Updated MaterialX values without rebaking textures")
                    continue

        _MTLX_GRAPH_STATES[key] = state
        _MTLX_GRAPH_FINGERPRINTS[key] = fingerprint
        _MTLX_AUTO_UPDATE_QUEUE[key] = {
            "material_name": material.name,
            "scene_name": scene.name,
            "fingerprint": fingerprint,
            "changed_at": now,
        }

    if not settings_for_auto_update():
        return 0.25
    if state._MTLX_BAKE_RUNNING or not _MTLX_AUTO_UPDATE_QUEUE:
        return 0.2
    if bpy.app.is_job_running("RENDER"):
        queued = next(iter(_MTLX_AUTO_UPDATE_QUEUE.values()))
        waiting_scene = bpy.data.scenes.get(queued["scene_name"])
        if waiting_scene is not None:
            waiting_scene.usdbake.status = (
                "Auto update queued until the current render finishes")
        return 0.2

    ready = sorted(
        _MTLX_AUTO_UPDATE_QUEUE.items(),
        key=lambda item: item[1]["changed_at"])
    key, queued = ready[0]
    if now - queued["changed_at"] < _MTLX_AUTO_UPDATE_DEBOUNCE:
        return 0.1
    material = bpy.data.materials.get(queued["material_name"])
    scene = bpy.data.scenes.get(queued["scene_name"])
    if material is None or scene is None or not scene.usdbake.auto_update_materialx:
        _MTLX_AUTO_UPDATE_QUEUE.pop(key, None)
        return 0.1
    if queued.get("value_update"):
        if _mtlx_update_translated_values(
                material, queued["previous_values"], queued["root_values"],
                queued["category"]):
            _MTLX_AUTO_UPDATE_QUEUE.pop(key, None)
            scene.usdbake.status = (
                "Updated MaterialX values without rebaking textures")
            return 0.2

    window_manager = bpy.context.window_manager
    window = bpy.context.window
    if window is None and window_manager is not None and window_manager.windows:
        window = window_manager.windows[0]
    if window is None:
        scene.usdbake.status = "Auto update waiting for a Blender window"
        return 0.5
    area = next(
        (candidate for candidate in window.screen.areas
         if candidate.type in ("NODE_EDITOR", "VIEW_3D")),
        None)
    region = next(
        (candidate for candidate in area.regions
         if candidate.type == "WINDOW"),
        None) if area is not None else None
    override = {"window": window, "scene": scene}
    if area is not None:
        override["area"] = area
    if region is not None:
        override["region"] = region
    _MTLX_AUTO_UPDATE_QUEUE.pop(key, None)
    state._MTLX_BAKE_RUNNING = True
    try:
        with bpy.context.temp_override(**override):
            result = bpy.ops.mtlx.bake_graph(
                'INVOKE_DEFAULT',
                material_name=material.name,
                auto_update=True)
    except (RuntimeError, TypeError, ValueError) as error:
        scene.usdbake.status = "Auto update could not start: %s" % error
        state._MTLX_BAKE_RUNNING = False
        return 0.2
    if result != {'RUNNING_MODAL'}:
        state._MTLX_BAKE_RUNNING = False
    return 0.2


def settings_for_auto_update():
    return any(
        getattr(scene, "usdbake", None)
        and scene.usdbake.auto_update_materialx
        for scene in bpy.data.scenes)
