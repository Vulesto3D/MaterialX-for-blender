"""legacy/operators"""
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
from ..common.library import _mtlx_library_setting, current_library_setting
from ..common.paths import _mtlx_temp_dir, _mtlx_viewport_resolution, find_python, last_line
from ..common.request import _mtlx_geomprop_uv_to_texcoord, _mtlx_split_attribute_inputs
from ..common.state import _MTLX_AUTO_UPDATE_QUEUE, _MTLX_GRAPH_FINGERPRINTS, _MTLX_GRAPH_STATES, _MTLX_NODE_ITEMS
from ..common.uv import _mtlx_request_uv_name, _mtlx_resolve_uv_name, _mtlx_wanted_uv_name
from .bake_worker import GRAPH_BAKE_WORKER_SRC
from .convert import _mtlx_can_convert, _mtlx_compatible_node_items, _mtlx_node_class_id
from .graph_request import _mtlx_graph_request
from .graph_state import _mtlx_material_graph_state
from .nodedefs import _mtlx_reload_node_defs
from .roots import _mtlx_find_active_material, _mtlx_scene_materials, _mtlx_selected_displacement_root, _mtlx_selected_surface_root
from .socketmap import PRINCIPLED_SOCKET_MAP
from .translate import _mtlx_apply_bake_result, _mtlx_translated_group
from ..common import state


class MTLX_OT_add_compatible_node(bpy.types.Operator):
    bl_idname = "mtlx.add_compatible_node"
    bl_label = "Add Compatible MaterialX Node"
    bl_description = "Add and connect a MaterialX node compatible with this input"

    target_node: bpy.props.StringProperty(options={'HIDDEN'})
    target_socket: bpy.props.StringProperty(options={'HIDDEN'})
    node_def: bpy.props.EnumProperty(items=_mtlx_compatible_node_items)
    bl_property = "node_def"

    @classmethod
    def poll(cls, context):
        return (context.area is not None
                and context.area.type == 'NODE_EDITOR'
                and getattr(context.space_data, "edit_tree", None) is not None)

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {'FINISHED'}

    def execute(self, context):
        tree = context.space_data.edit_tree
        target_node = tree.nodes.get(self.target_node)
        target_socket = next(
            (socket for socket in target_node.inputs
             if socket.identifier == self.target_socket),
            None) if target_node else None
        definition = state._MTLX_NODE_DEFS.get(self.node_def)
        if target_socket is None or definition is None:
            self.report({'ERROR'}, "MaterialX input or node definition is unavailable")
            return {'CANCELLED'}

        compatible_outputs = sorted(
            (output for output in definition["outputs"]
             if _mtlx_can_convert(output["type"], target_socket.mtlx_type)),
            key=lambda output: output["type"] != target_socket.mtlx_type)
        if not compatible_outputs:
            self.report({'ERROR'}, "Selected node has no compatible output")
            return {'CANCELLED'}

        node = tree.nodes.new(_mtlx_node_class_id(self.node_def))
        node.location = (
            target_node.location.x - 240.0,
            target_node.location.y)
        output = next(
            (socket for socket in node.outputs
             if socket.name == compatible_outputs[0]["name"]),
            None)
        if output is None:
            tree.nodes.remove(node)
            self.report({'ERROR'}, "Selected node output is unavailable")
            return {'CANCELLED'}
        tree.links.new(output, target_socket)
        tree.nodes.active = node
        node.select = True
        return {'FINISHED'}


class MTLX_OT_refresh_nodes(bpy.types.Operator):
    bl_idname = "mtlx.refresh_nodes"
    bl_label = "Reload MaterialX Library"
    bl_description = (
        "Re-read the MaterialX library folder (empty = the add-on's bundled "
        "libraries) and rebuild the MaterialX nodes")

    def execute(self, context):
        scene = getattr(context, "scene", None)
        settings = getattr(scene, "usdbake", None) if scene is not None else None
        lib_setting = (
            _mtlx_library_setting(settings)
            if settings is not None else current_library_setting())
        try:
            count = _mtlx_reload_node_defs(lib_setting)
        except (OSError, RuntimeError, ValueError) as error:
            self.report({'ERROR'}, "MaterialX node library load failed: %s" % error)
            return {'CANCELLED'}
        osl_note = ""
        try:
            from ..osl.runtime import reload_osl
            osl_count, _groups = reload_osl(context=context, refresh_nodes=True)
            osl_note = " (OSL way: %d)" % osl_count
        except Exception as error:
            self.report({'WARNING'}, "OSL library not reloaded: %s" % error)
        status_msg = "Loaded %d MaterialX node definitions%s" % (count, osl_note)
        if settings is not None:
            settings.status = status_msg
        self.report({'INFO'}, status_msg)
        return {'FINISHED'}


def _mtlx_new_material_scaffold(name, root_class_id):
    """New material holding: a MaterialX surface node (`root_class_id`) wired
    to a MaterialX Output, plus the TranslatedMaterialX Principled group that
    the bake fills. Returns (material, root_node, mtlx_output_node)."""
    material = bpy.data.materials.new(name)
    material.use_nodes = True
    nodes = material.node_tree.nodes
    links = material.node_tree.links
    nodes.clear()
    root = nodes.new(root_class_id)
    root.location = (-900, 0)
    root.label = "MaterialX Surface"
    mtlx_output = nodes.new("MTLXMaterialOutputNode")
    mtlx_output.location = (-550, 0)
    links.new(root.outputs[0], mtlx_output.inputs["Surface"])
    output = nodes.new("ShaderNodeOutputMaterial")
    output.location = (400, -500)
    translated_node, translated_tree = _mtlx_translated_group(material, nodes)
    translated_node.location = (0, -500)
    translated_tree.nodes.clear()
    group_output = translated_tree.nodes.new("NodeGroupOutput")
    group_output.location = (400, 0)
    principled = translated_tree.nodes.new("ShaderNodeBsdfPrincipled")
    principled.location = (100, 0)
    principled.label = "Principled Bake Target"
    translated_tree.links.new(
        principled.outputs["BSDF"], group_output.inputs["Surface"])
    links.new(translated_node.outputs["Surface"], output.inputs["Surface"])
    links.new(
        translated_node.outputs["Displacement"], output.inputs["Displacement"])
    nodes.active = root
    root.select = True
    return material, root, mtlx_output


def _mtlx_find_node_def(name):
    """NodeDef for `name`; falls back to the highest versioned/inherited
    variant (ND_x -> ND_x_23) when the plain name has no outputs of its own."""
    if name in state._MTLX_NODE_DEFS:
        return state._MTLX_NODE_DEFS[name]
    candidates = sorted(
        key for key in state._MTLX_NODE_DEFS
        if key.startswith(name + "_") and key[len(name) + 1:].isdigit())
    return state._MTLX_NODE_DEFS[candidates[-1]] if candidates else None


class MTLX_OT_create_material(bpy.types.Operator):
    bl_idname = "mtlx.create_material"
    bl_label = "Create MaterialX Material"
    bl_description = (
        "Create a MaterialX surface graph with an output selector and a "
        "Principled bake target")

    surface_type: bpy.props.EnumProperty(
        name="Surface",
        items=(
            ("OPENPBR", "OpenPBR", "Create an OpenPBR surface material"),
            ("STANDARD", "Standard Surface", "Create a Standard Surface material"),
        ),
        default="OPENPBR",
    )

    def execute(self, context):
        prefix = (
            "ND_open_pbr_surface_surfaceshader"
            if self.surface_type == "OPENPBR"
            else "ND_standard_surface_surfaceshader"
        )
        surface = next(((name, node_id) for name, node_id, _ in _MTLX_NODE_ITEMS
                        if name.startswith(prefix)), None)
        if surface is None:
            label = "OpenPBR" if self.surface_type == "OPENPBR" else "Standard Surface"
            self.report({'ERROR'}, "No %s NodeDef loaded; refresh the MaterialX libraries" % label)
            return {'CANCELLED'}
        material, root, _mtlx_output = _mtlx_new_material_scaffold(
            "MaterialX Material", surface[1])
        obj = context.active_object
        if obj is not None and obj.type == "MESH":
            if obj.data.materials:
                obj.data.materials[obj.active_material_index] = material
            else:
                obj.data.materials.append(material)
        graph_state = _mtlx_material_graph_state(
            material, context.scene.usdbake,
            frame_value=context.scene.frame_current)
        _MTLX_GRAPH_STATES[material.as_pointer()] = graph_state
        _MTLX_GRAPH_FINGERPRINTS[material.as_pointer()] = (
            graph_state["fingerprint"])
        context.scene.usdbake.status = "Created MaterialX material: " + material.name
        return {'FINISHED'}


class MTLX_OT_bake_graph(bpy.types.Operator):
    bl_idname = "mtlx.bake_graph"
    bl_label = "Bake MaterialX to Principled"
    bl_description = (
        "Bake the surface connected to MaterialX Output into a "
        "TranslatedMaterialX Principled group")

    all_scene: bpy.props.BoolProperty(
        name="All MaterialX materials in the current scene",
        default=False,
    )
    material_name: bpy.props.StringProperty(options={'HIDDEN'})
    auto_update: bpy.props.BoolProperty(options={'HIDDEN'}, default=False)

    _timer = None
    _proc = None
    _log = None
    _logpath = ""
    _jobs = []
    _job_index = 0
    _warnings = []
    _python = ""
    _env = None
    _worker_path = ""

    def _redraw(self, context):
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()

    def _start_job(self, context):
        job = self._jobs[self._job_index]
        with open(job["request_path"], "w", encoding="utf-8") as request_file:
            json.dump(job["request"], request_file, indent=2)
        with open(job["result_path"], "w", encoding="utf-8") as result_file:
            json.dump({}, result_file)
        self._logpath = job["log_path"]
        self._log = open(self._logpath, "w", encoding="utf-8")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self._proc = subprocess.Popen(
                [self._python, self._worker_path,
                 job["request_path"], job["result_path"]],
                stdout=self._log, stderr=subprocess.STDOUT, env=self._env,
                creationflags=flags)
        except OSError:
            self._log.close()
            self._log = None
            raise
        context.scene.usdbake.status = "Baking %s (%d/%d)" % (
            job["material_name"], self._job_index + 1, len(self._jobs))
        state._MTLX_BAKE_RUNNING = True
        self._redraw(context)

    def invoke(self, context, event):
        settings = context.scene.usdbake
        if self.auto_update and not settings.auto_update_materialx:
            return {'CANCELLED'}
        output_dir = _mtlx_temp_dir(settings)

        materials = []
        if self.all_scene:
            materials = _mtlx_scene_materials(context.scene)
        elif self.material_name:
            material = bpy.data.materials.get(self.material_name)
            if material is None:
                self.report({'ERROR'}, "Material for MaterialX update no longer exists")
                return {'CANCELLED'}
            materials.append(material)
        else:
            material = _mtlx_find_active_material(context)
            if material is None:
                self.report({'ERROR'}, "Choose an active material in the Shader Editor")
                return {'CANCELLED'}
            materials.append(material)

        self._jobs = []
        for material in materials:
            try:
                root = _mtlx_selected_surface_root(material)
            except RuntimeError as error:
                self.report(
                    {'ERROR'}, str(error))
                return {'CANCELLED'}
            if root is None:
                continue
            category = root.get("materialx_category", "")
            if category not in PRINCIPLED_SOCKET_MAP:
                self.report(
                    {'ERROR'}, "Unsupported MaterialX surface on %s: %s" %
                    (material.name, category))
                return {'CANCELLED'}

            material_users = [
                obj for obj in context.scene.objects
                if obj.type == "MESH"
                and any(slot.material == material for slot in obj.material_slots)
            ]
            wanted_uv = _mtlx_wanted_uv_name(material)
            ignore_uv = settings.ignore_uv_requirement
            missing_uv = [] if ignore_uv else [
                obj.name for obj in material_users
                if not _mtlx_resolve_uv_name(obj.data, wanted_uv)]
            if missing_uv:
                self.report(
                    {'ERROR'},
                    "%s needs UV maps on: %s" %
                    (material.name, ", ".join(missing_uv[:5])))
                return {'CANCELLED'}

            job_index = len(self._jobs) + 1
            safe_material = re.sub(r"[^A-Za-z0-9_-]", "_", material.name)
            safe_tag = "%s_%03d" % (safe_material, job_index)
            try:
                displacement_root = _mtlx_selected_displacement_root(material)
                graph_state = _mtlx_material_graph_state(
                    material, settings,
                    frame_value=context.scene.frame_current)
                graph_fingerprint = graph_state["fingerprint"]
                _MTLX_GRAPH_STATES[material.as_pointer()] = graph_state
                _MTLX_GRAPH_FINGERPRINTS[material.as_pointer()] = (
                    graph_fingerprint)
                _MTLX_AUTO_UPDATE_QUEUE.pop(material.as_pointer(), None)
                request = _mtlx_graph_request(
                    root, output_dir, _mtlx_viewport_resolution(settings), _mtlx_library_setting(settings),
                    material.name,
                    displacement_root=displacement_root,
                    frame_value=context.scene.frame_current,
                    keep_frame_node=(settings.frame_mode == "NODE"))
                if material_users and settings.geomprop_uv_in_bake:
                    _mtlx_geomprop_uv_to_texcoord(
                        request, material_users[0].data)
                direct_attributes, indirect_attributes = (
                    _mtlx_split_attribute_inputs(
                        request, keep_indirect_baked=True))
                request["direct_attributes"] = direct_attributes
                request["attribute_warnings"] = indirect_attributes
                if not request.get("uv_map") and material_users:
                    request["uv_map"] = _mtlx_request_uv_name(
                        request, material_users[0].data, wanted_uv,
                        convert=not ignore_uv)
            except (KeyError, RuntimeError, TypeError, ValueError) as error:
                self.report(
                    {'ERROR'}, "Cannot serialize %s: %s" % (material.name, error))
                return {'CANCELLED'}
            self._jobs.append({
                "material_name": material.name,
                "graph_fingerprint": graph_fingerprint,
                "request": request,
                "request_path": os.path.join(output_dir, safe_tag + "_request.json"),
                "result_path": os.path.join(output_dir, safe_tag + "_result.json"),
                "log_path": os.path.join(output_dir, safe_tag + "_bake_log.txt"),
            })

        if not self._jobs:
            message = (
                "No MaterialX surface materials found in the current scene"
                if self.all_scene
                else "The active material has no MaterialX surface node")
            self.report({'ERROR'}, message)
            return {'CANCELLED'}

        self._python = find_python()
        self._env = os.environ.copy()
        if os.path.abspath(self._python) != os.path.abspath(sys.executable):
            self._env.pop("PYTHONHOME", None)
        self._env["PYTHONUNBUFFERED"] = "1"
        worker_path = os.path.join(
            _mtlx_temp_dir(settings), "mtlx_graph_bake_worker.py")
        with open(worker_path, "w", encoding="utf-8") as worker_file:
            worker_file.write(GRAPH_BAKE_WORKER_SRC)
        self._worker_path = worker_path
        self._job_index = 0
        self._warnings = []
        try:
            self._start_job(context)
        except OSError as error:
            self.report({'ERROR'}, "Cannot start MaterialX worker: %s" % error)
            return {'CANCELLED'}
        self._timer = context.window_manager.event_timer_add(
            0.5, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def _finish(self, context):
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        if self._log is not None:
            self._log.close()
            self._log = None
        state._MTLX_BAKE_RUNNING = False

    def modal(self, context, event):
        if event.type == 'ESC':
            if self._proc.poll() is None:
                self._proc.kill()
            self._finish(context)
            context.scene.usdbake.status = "MaterialX bake cancelled"
            self._redraw(context)
            return {'CANCELLED'}
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        if self._proc.poll() is None:
            context.scene.usdbake.status = (
                last_line(self._logpath)
                or "Baking %s (%d/%d)" %
                (self._jobs[self._job_index]["material_name"],
                 self._job_index + 1, len(self._jobs)))
            self._redraw(context)
            return {'PASS_THROUGH'}

        self._finish(context)
        if self._proc.returncode != 0:
            material_name = self._jobs[self._job_index]["material_name"]
            context.scene.usdbake.status = (
                "MaterialX bake failed for %s: %s" %
                (material_name, last_line(self._logpath)))
            self.report({'ERROR'}, "MaterialX bake failed; see " + self._logpath)
            return {'CANCELLED'}
        try:
            job = self._jobs[self._job_index]
            with open(job["result_path"], "r", encoding="utf-8") as result_file:
                result = json.load(result_file)
            material = bpy.data.materials.get(job["material_name"])
            if material is None:
                raise RuntimeError("Material was removed before baking completed")
            result["direct_attributes"] = job["request"].get(
                "direct_attributes", {})
            result["attribute_warnings"] = job["request"].get(
                "attribute_warnings", [])
            self._warnings.extend(
                (job["material_name"], warning)
                for warning in _mtlx_apply_bake_result(material, result))
        except (OSError, ValueError, RuntimeError, TypeError) as error:
            context.scene.usdbake.status = "MaterialX bake apply failed: %s" % error
            self.report({'ERROR'}, context.scene.usdbake.status)
            return {'CANCELLED'}
        self._job_index += 1
        if self._job_index < len(self._jobs):
            try:
                self._start_job(context)
            except OSError as error:
                self._finish(context)
                context.scene.usdbake.status = (
                    "Cannot start MaterialX worker for next material: %s" % error)
                self.report({'ERROR'}, context.scene.usdbake.status)
                return {'CANCELLED'}
            return {'PASS_THROUGH'}

        status = "Baked %d MaterialX material(s) into Principled" % len(self._jobs)
        if self._warnings:
            status += " (%d unmapped inputs; see console)" % len(self._warnings)
            for material_name, warning in self._warnings:
                print("MaterialX bake warning: %s: %s" % (material_name, warning))
            self.report({'WARNING'}, status)
        context.scene.usdbake.status = status
        self._redraw(context)
        return {'FINISHED'}
