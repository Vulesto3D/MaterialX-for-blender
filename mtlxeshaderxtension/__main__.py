"""mtlxshader - MaterialX authoring, export and import for Blender (Cycles).

This file is the GUI only: properties, preferences, panels, menus and the
registration. The logic lives in folders by what it does:

  common/    shared helpers: library folders, temp paths, UV handling, request fixes
  osl/       LIVE OSL: MaterialX nodes as OSL Script nodes (Cycles renders them
             directly); graph adapter for the export, materials, menus, OSL generator
  legacy/    NO OSL: custom MaterialX nodes, serializer, bake worker, translation to
             Principled, auto-update
  export/    USD + .mtlx export        importer/  USD import
  api.py     what export / importer call (mode aware)

Node System (N panel > MaterialX Dev Settings): Live OSL or No OSL (bake to Principled).

Install: Edit > Preferences > Get Extensions > Install from Disk (zip).
"""
import json
import textwrap
from pathlib import Path
import bpy

from . import api as _api
from .common import state
from .common.extensions import register_extensions, unregister_extensions
from .common.library import (
    _MTLX_DEFAULT_LIBRARY_PATHS, _MTLX_LIBRARY_SOURCE_ITEMS,
    _mtlx_blender_library_dir, _mtlx_find_houdini_library_dir,
    _mtlx_library_scan_roots, _mtlx_library_setting,
    _mtlx_resolve_library_setting, current_library_roots)
from .common.mode import is_osl, node_mode
from .common.nodewidth import _mtlx_apply_node_width
from .common.paths import _mtlx_prefs, _mtlx_viewport_resolution
from .legacy.autoupdate import _mtlx_auto_update_poll
from .legacy.graph_state import _mtlx_material_graph_state
from .legacy.nodedefs import (
    _mtlx_register_node_defs, _mtlx_reload_node_defs,
    _mtlx_unregister_node_defs)
from .legacy.nodes import MTLXMaterialOutputNode, MTLXNodeSocket
from .legacy.operators import (
    MTLX_OT_add_compatible_node, MTLX_OT_bake_graph, MTLX_OT_create_material,
    MTLX_OT_refresh_nodes)
from .legacy.roots import _mtlx_surface_roots
from .legacy.userconvert import _mtlx_user_convert_poll
from .osl import runtime as _osl_runtime
from .osl.batch import NODE_OT_mtlx_osl_generate_all, NODE_OT_mtlx_osl_open_log
from .osl.families import get_lib
from .osl.mtlxlib import LOG_NAME, OUT, write_log
from .osl.nodes import MTLX_OSL_Node, _SSS_LABEL, _inner_script, _subsurface_changed, gpu_safe_summary
from .osl.operators import (
    MTLX_OT_osl_create_material, NODE_OT_mtlx_osl_add, NODE_OT_mtlx_osl_fix,
    NODE_OT_mtlx_osl_insert_convert, NODE_OT_mtlx_osl_pick_variant,
    NODE_OT_mtlx_osl_place, NODE_OT_mtlx_osl_regen_all,
    NODE_OT_mtlx_osl_variant, NODE_OT_mtlx_osl_check_image_files,
    NODE_OT_mtlx_image_find_folder, NODE_OT_mtlx_image_relink_file, NODE_OT_mtlx_image_use_file,
    NODE_OT_mtlx_image_select_node, NODE_OT_mtlx_image_to_blender,
    TEX_MENU_CLASSES, draw_nd_images,
    _active_osl_node, _active_shader_tree)
from .osl.slots import MAX_ENUM, _eid, _slots

_MTLX_ADDON_ID = state._MTLX_ADDON_ID
_RELOADING_LIBRARY = False

_MTLX_MODE_ITEMS = [
    ('OSL', "Live OSL",
     "MaterialX nodes are OSL Script nodes generated from the MaterialX library; "
     "Cycles renders them directly (no translation, no bake)"),
    ('LEGACY', "No OSL (bake)",
     "Custom MaterialX nodes, translated and baked to a Principled material "
     "(works without OSL)"),
]

_MTLX_PRINCIPLED_ITEMS = [
    ('STANDARD', "Standard Surface",
     "Convert Principled BSDF nodes to MaterialX Standard Surface on export"),
    ('OPENPBR', "OpenPBR Surface",
     "Convert Principled BSDF nodes to MaterialX OpenPBR Surface on export"),
]


def _mtlx_redraw_all():
    wm = getattr(bpy.context, "window_manager", None)
    if wm is None:
        return
    for window in getattr(wm, "windows", ()):
        for area in window.screen.areas:
            area.tag_redraw()


def _sync_library_to_prefs(settings):
    prefs = _mtlx_prefs()
    if prefs is None:
        return
    prefs.default_library_source = settings.mtlx_library_source
    prefs.default_library_paths = settings.mtlx_library_paths
    prefs.default_houdini_library_path = settings.houdini_library_path


def _sync_library_to_scenes(prefs):
    try:
        scenes = tuple(getattr(bpy.data, "scenes", ()))
    except (AttributeError, RuntimeError):
        scenes = ()
    for scene in scenes:
        settings = getattr(scene, "usdbake", None)
        if settings is None:
            continue
        settings.mtlx_library_source = prefs.default_library_source
        settings.mtlx_library_paths = prefs.default_library_paths
        settings.houdini_library_path = prefs.default_houdini_library_path


def _reload_library_and_osl(context, setting_path, status_target=None):
    count = 0
    status_msg = ""
    try:
        count = _mtlx_reload_node_defs(setting_path)
    except Exception as error:
        status_msg = "MaterialX node library load failed: %s" % error
    try:
        osl_count, _groups = _osl_runtime.reload_osl(
            context=context, refresh_nodes=True)
        if not status_msg:
            status_msg = (
                "Loaded %d MaterialX node definitions (OSL way: %d)" %
                (count, osl_count))
    except Exception as error:
        status_msg = "OSL library reload failed: %s" % error
    if status_target is not None and status_msg:
        status_target.status = status_msg
    return status_msg


def _mtlx_library_changed(self, context):
    global _RELOADING_LIBRARY
    if _RELOADING_LIBRARY:
        return
    _RELOADING_LIBRARY = True
    try:
        _sync_library_to_prefs(self)
        setting = _mtlx_library_setting(self)
        _reload_library_and_osl(context, setting, status_target=self)
        _mtlx_redraw_all()
    finally:
        _RELOADING_LIBRARY = False


def _mtlx_prefs_library_changed(self, context):
    global _RELOADING_LIBRARY
    if _RELOADING_LIBRARY:
        return
    _RELOADING_LIBRARY = True
    try:
        _sync_library_to_scenes(self)
        scene = getattr(context, "scene", None)
        status_target = getattr(scene, "usdbake", None) if scene is not None else None
        setting = _mtlx_resolve_library_setting(
            self.default_library_source,
            self.default_library_paths,
            getattr(self, "default_houdini_library_path", ""))
        _reload_library_and_osl(context, setting, status_target=status_target)
        _mtlx_redraw_all()
    finally:
        _RELOADING_LIBRARY = False


def _mtlx_node_mode_changed(self, context):
    state.NODE_MODE = self.node_mode
    _mtlx_redraw_all()




def _mtlx_menu_callbacks():
    return bpy.app.driver_namespace.setdefault("usd_mtlx_menu_callbacks", {})


class MTLX_MT_add_nodes(bpy.types.Menu):
    bl_idname = "MTLX_MT_add_nodes"
    bl_label = "MaterialX"

    def draw(self, context):
        layout = self.layout
        operator = layout.operator(
            "node.add_node", text="MaterialX Output", icon='NODE')
        operator.type = MTLXMaterialOutputNode.bl_idname
        operator.use_transform = True
        layout.separator()
        if not state._MTLX_GROUP_ITEMS:
            layout.label(text="No MaterialX definitions loaded")
            return
        for group, menu_id in state._MTLX_GROUP_ITEMS:
            layout.menu(menu_id, text=group.replace("_", " ").title())


def _mtlx_sync_houdini_ramp_flag(self, context):
    state._MTLX_USE_HOUDINI_RAMP = bool(self.use_houdini_ramp)


_MTLX_CONVERT_ITEMS = [
    ('API', "API (automatic)",
     "Add conversion nodes automatically in the exported/baked graph "
     "(one per source output and type, never duplicated)"),
    ('USER', "User (manual)",
     "Nothing is added; add MaterialX convert nodes yourself. A type "
     "mismatch is reported as an error"),
    ('USER_HELP', "User (manual+help)",
     "Like User (manual), but when you connect two sockets of different "
     "types, a convert node is inserted between them in your node tree"),
]


_MTLX_FRAME_ITEMS = [
    ('NODE', "Frame node (ND_frame_float)",
     "Default: the frame is written as an ND_frame_float node, so it "
     "follows scene time"),
    ('CONSTANT', "Constant value",
     "The current frame is written as a constant value"),
]


_MTLX_SSS_ITEMS = [
    ("OFF", "Off", "No subsurface term in the OSL nodes (default, safe on CPU and GPU)"),
    ("RANDOM_WALK", "Full BSSRDF (Random Walk)",
     "Native Cycles anisotropic Random Walk BSSRDF (closest to OpenPBR standard). May crash on GPU"),
]


class MTLX_OSL_Props(bpy.types.PropertyGroup):
    scope: bpy.props.EnumProperty(
        name="Scope",
        description="Which MaterialX nodedefs to generate OSL for",
        items=[
            ("ALL", "All MaterialX Nodes", "Generate and test OSL shaders for every nodedef in the MaterialX library"),
            ("SHADERS", "Shader Outputs Only", "Only nodedefs outputting surfaceshader, volumeshader, lightshader, displacementshader, BSDF, EDF, or VDF"),
        ],
        default="ALL",
    )
    output_dir: bpy.props.StringProperty(
        name="Output Folder",
        description="Folder where generated .osl files are written during batch generation",
        subtype="DIR_PATH",
        default=str(OUT / "all_osl"),
    )
    compile_test: bpy.props.BoolProperty(
        name="Compile-test with OSL",
        description="Compile every generated .osl in a crash-safe headless Cycles worker and record errors/crashes to mtlx_osl_all.log",
        default=True,
    )
    subsurface_mode: bpy.props.EnumProperty(
        name="Subsurface",
        description="Subsurface closure written into the OSL (Off or Full BSSRDF Random Walk). "
                    "Real BSSRDF closures can crash Blender when Cycles renders OSL on the GPU",
        items=_MTLX_SSS_ITEMS,
        default="OFF", update=_subsurface_changed)
    status: bpy.props.StringProperty(name="Status", default="Ready")




def _mtlx_tree_menu(self, context):
    if (context.space_data is not None
            and context.space_data.tree_type == "ShaderNodeTree"
            and not is_osl()):
        self.layout.menu("MTLX_MT_add_nodes", text="MaterialX")


def _osl_tree_menu(self, context):
    if (context.space_data is not None
            and context.space_data.tree_type == "ShaderNodeTree" and is_osl()):
        self.layout.operator_context = "INVOKE_DEFAULT"
        self.layout.operator("node.mtlx_osl_add", text="MaterialX OSL...", icon="NODE")
        self.layout.menu("NODE_MT_mtlx_osl_root", icon="NODE")



class USDBAKE_Props(bpy.types.PropertyGroup):
    node_mode: bpy.props.EnumProperty(
        name="Node System",
        description="Live OSL: MaterialX nodes are OSL Script nodes that Cycles renders directly. "
                    "No OSL: custom MaterialX nodes translated / baked to a Principled material",
        items=_MTLX_MODE_ITEMS, default='OSL', update=_mtlx_node_mode_changed)
    convert_mode: bpy.props.EnumProperty(
        name="Convert Nodes",
        description="How type-conversion nodes are handled (see the options)",
        items=_MTLX_CONVERT_ITEMS,
        default='API')
    frame_mode: bpy.props.EnumProperty(
        name="Frame",
        description="How the current frame is written in export and bake",
        items=_MTLX_FRAME_ITEMS,
        default='NODE')
    ignore_uv_requirement: bpy.props.BoolProperty(
        name="Ignore UV map requirement",
        description=(
            "Don't require UV maps on the objects and don't convert vector "
            "attributes into UV maps (UVs stored as a plain attribute, read "
            "through Attribute / geompropvalue nodes, keep working)"),
        default=False)
    geomprop_uv_in_bake: bpy.props.BoolProperty(
        name="Resolve UV attributes in bake",
        description=(
            "geompropvalue nodes that name a UV map of the mesh are baked "
            "as that UV map (the bake has no mesh attributes otherwise). "
            "Other attribute names are not available in the bake"),
        default=True)
    uv_by_texcoord_index: bpy.props.BoolProperty(
        name="UV map by texcoord index",
        description=(
            "On: the exported .mtlx uses texcoord nodes and their index to "
            "choose the UV map. Off (default): texcoord nodes are exported as "
            "geompropvalue nodes named after the UV map (the first UV map is "
            "'st' in the USD export). With a single UV map both work"),
        default=False)
    invert_specular_weight: bpy.props.BoolProperty(
        name="OpenPBR: invert specular weight",
        description=(
            "For Unreal Engine: Unreal loads OpenPBR incorrectly with respect "
            "to roughness, and to match the Blender/Karma look the "
            "specular_weight has to be 0 (value 1 becomes 0, 0.25 becomes "
            "0.75). Exports 1 - specular_weight on OpenPBR surfaces only; "
            "connected values get a subtract node. Standard Surface is never "
            "changed"),
        default=False)
    transmission_uses_color: bpy.props.BoolProperty(
        name="Transmission uses Transmission Color",
        description=(
            "When transmission is above 0, drive Principled Base Color from "
            "the MaterialX transmission color instead of base color "
            "(Principled has no separate transmission color)"),
        default=True)
    wide_nodes: bpy.props.BoolProperty(
        name="Wide MaterialX nodes",
        description="Make MaterialX nodes wide enough to read their inputs",
        default=True, update=_mtlx_apply_node_width)
    node_width: bpy.props.FloatProperty(
        name="Node width", default=240.0, min=140.0, max=1000.0,
        description="Width of MaterialX nodes when wide nodes are enabled",
        update=_mtlx_apply_node_width)
    res: bpy.props.IntProperty(
        name="Final Resolution", default=2048, min=64, max=8192,
        description="Resolution of final bakes (export): max quality")
    viewport_downgrade: bpy.props.EnumProperty(
        name="Viewport Bake",
        description="Viewport bake size = Final Resolution divided by this factor",
        items=[
            ('1X', "1x (full)", "Same as Final Resolution"),
            ('2X', "2x (1/2)", "Half Final Resolution"),
            ('4X', "4x (1/4)", "Quarter Final Resolution"),
            ('8X', "8x (1/8)", "One eighth of Final Resolution"),
            ('16X', "16x (1/16)", "One sixteenth of Final Resolution"),
        ],
        default='1X')
    principled_target: bpy.props.EnumProperty(
        name="Principled BSDF Target",
        description="MaterialX surface shader type created when exporting a Principled BSDF node",
        items=_MTLX_PRINCIPLED_ITEMS,
        default='STANDARD')
    use_houdini_ramp: bpy.props.BoolProperty(
        name="Houdini Ramp nodes",
        description=(
            "ON: convert Blender ColorRamp to Houdini nodes (# MtlX Huniformramp # MtlX Hinvlinear). "
            "OFF: convert ColorRamp to standard ND_ramp (NOT nd_ramp_gradient; portable MaterialX for Unreal Engine and standard DCCs)"),
        default=False,
        update=_mtlx_sync_houdini_ramp_flag,
    )
    mtlx_library_source: bpy.props.EnumProperty(
        name="MaterialX Library",
        description="Which MaterialX libraries (NodeDefs and implementations) to use",
        items=_MTLX_LIBRARY_SOURCE_ITEMS,
        default='ADDON',
        update=_mtlx_library_changed)
    mtlx_library_paths: bpy.props.StringProperty(
        name="Custom Folder",
        description=(
            "Folder with MaterialX libraries, used when the library is set to "
            "Custom folder (empty = the add-on's bundled libraries)"),
        subtype='DIR_PATH',
        default=_MTLX_DEFAULT_LIBRARY_PATHS,
        update=_mtlx_library_changed)
    houdini_library_path: bpy.props.StringProperty(
        name="Houdini Folder",
        description=(
            "Houdini install folder or its materialx/libraries subfolder, e.g. "
            r"C:\Houdini\houdini\materialx\libraries "
            "(empty = auto-detect Houdini install)"),
        subtype='DIR_PATH',
        default="",
        update=_mtlx_library_changed)
    lock_unsupported: bpy.props.BoolProperty(
        name="Lock unsupported surface parameters", default=True,
        description=(
            "ON: OpenPBR / Standard Surface parameters Blender's Principled "
            "shader cannot use are greyed out. OFF: they can be edited (no "
            "visual change in Blender) and are still written on export"))
    texture_storage: bpy.props.EnumProperty(
        name="Baked Textures",
        description="Where baked maps live. Everything else is temp-only",
        items=[('PACK', "Pack in .blend", "Pack the maps into the .blend file"),
               ('FILE', "Next to .blend",
                "Keep the maps in 'mtlxtextures' next to the saved .blend "
                "(an unsaved .blend packs instead)")],
        default='PACK')
    auto_update_materialx: bpy.props.BoolProperty(
        name="Auto-update translated shader",
        description=(
            "Update unlinked surface values directly and rebake other graph "
            "changes; texture bakes wait until an active render finishes"),
        default=True,
    )
    status: bpy.props.StringProperty(name="Status", default="Idle")


class MTLX_Prefs(bpy.types.AddonPreferences):
    bl_idname = _MTLX_ADDON_ID

    default_node_mode: bpy.props.EnumProperty(
        name="Node System", items=_MTLX_MODE_ITEMS, default='OSL')
    default_convert_mode: bpy.props.EnumProperty(
        name="Convert Nodes", items=_MTLX_CONVERT_ITEMS, default='API')
    default_frame_mode: bpy.props.EnumProperty(
        name="Frame", items=_MTLX_FRAME_ITEMS, default='NODE')
    default_invert_specular_weight: bpy.props.BoolProperty(
        name="OpenPBR: invert specular weight", default=False)
    default_uv_by_texcoord_index: bpy.props.BoolProperty(
        name="UV map by texcoord index", default=False)
    default_geomprop_uv_in_bake: bpy.props.BoolProperty(
        name="Resolve UV attributes in bake", default=True)
    default_ignore_uv_requirement: bpy.props.BoolProperty(
        name="Ignore UV map requirement", default=False)
    default_transmission_uses_color: bpy.props.BoolProperty(
        name="Transmission uses Transmission Color", default=True)
    default_lock_unsupported: bpy.props.BoolProperty(
        name="Lock unsupported surface parameters", default=True)
    default_wide_nodes: bpy.props.BoolProperty(
        name="Wide MaterialX nodes", default=True)
    default_auto_update_materialx: bpy.props.BoolProperty(
        name="Auto-update MaterialX (No OSL)", default=True)
    default_texture_storage: bpy.props.EnumProperty(
        name="Baked Textures",
        items=[('PACK', "Pack in .blend", ""), ('FILE', "Next to .blend", "")],
        default='PACK')
    default_node_width: bpy.props.FloatProperty(
        name="Node width", default=240.0, min=140.0, max=1000.0)
    default_principled_target: bpy.props.EnumProperty(
        name="Principled BSDF Target", items=_MTLX_PRINCIPLED_ITEMS, default='STANDARD')
    default_use_houdini_ramp: bpy.props.BoolProperty(
        name="Houdini Ramp nodes", default=False)
    default_osl_subsurface_mode: bpy.props.EnumProperty(
        name="OSL Subsurface",
        items=_MTLX_SSS_ITEMS,
        default="OFF")
    default_image_search_recursive: bpy.props.BoolProperty(
        name="Search subfolders", default=True,
        description="Missing texture folder search also looks in subfolders")
    default_export_bake_whole_graph: bpy.props.BoolProperty(
        name="Bake whole graph to image", default=False)
    default_export_y_up: bpy.props.BoolProperty(name="Y-up axis", default=True)
    default_export_export_lights: bpy.props.BoolProperty(name="Lights", default=True)
    default_export_export_world: bpy.props.BoolProperty(name="Environment light (World)", default=True)
    default_export_export_cameras: bpy.props.BoolProperty(name="Cameras", default=True)
    default_export_relative_textures: bpy.props.BoolProperty(name="Relative texture paths", default=True)
    default_export_copy_textures: bpy.props.BoolProperty(name="Copy textures next to .mtlx", default=False)
    default_export_create_missing_uv: bpy.props.BoolProperty(name="Create missing UVs", default=False)
    default_export_embed_network: bpy.props.BoolProperty(name="Embed MaterialX network in USD", default=False)
    default_export_frame_range: bpy.props.EnumProperty(
        name="Frame Range",
        items=[('SCENE', "Scene", ""), ('CUSTOM', "Custom", "")],
        default='SCENE')
    default_export_frame_start: bpy.props.IntProperty(
        name="Start", default=0, description="Default first frame of the Custom range")
    default_export_frame_end: bpy.props.IntProperty(
        name="End", default=250, description="Default last frame of the Custom range")
    default_res: bpy.props.IntProperty(
        name="Final Resolution", default=2048, min=64, max=8192,
        description="Default resolution of final bakes (export)")
    default_viewport_downgrade: bpy.props.EnumProperty(
        name="Viewport Scale",
        description="Default viewport bake size = Final Resolution divided by this factor",
        items=[('1X', "1x (full)", ""), ('2X', "2x (1/2)", ""), ('4X', "4x (1/4)", ""),
               ('8X', "8x (1/8)", ""), ('16X', "16x (1/16)", "")],
        default='1X')
    default_library_source: bpy.props.EnumProperty(
        name="MaterialX Library",
        description="Default MaterialX library source",
        items=_MTLX_LIBRARY_SOURCE_ITEMS,
        default='ADDON',
        update=_mtlx_prefs_library_changed)
    default_library_paths: bpy.props.StringProperty(
        name="Custom Library Folder", subtype='DIR_PATH',
        description="Folder with MaterialX libraries for the Custom folder source",
        default=_MTLX_DEFAULT_LIBRARY_PATHS,
        update=_mtlx_prefs_library_changed)
    default_houdini_library_path: bpy.props.StringProperty(
        name="Houdini Folder", subtype='DIR_PATH',
        description=(
            "Houdini install folder or its materialx/libraries subfolder, e.g. "
            r"C:\Houdini\houdini\materialx\libraries "
            "(empty = auto-detect Houdini install)"),
        default="",
        update=_mtlx_prefs_library_changed)
    default_import_light_intensity_scale: bpy.props.FloatProperty(
        name="Import Light Intensity Scale",
        description="Default scale multiplier for imported USD lights",
        default=0.01, min=0.0, soft_max=10.0)

    def draw(self, context):
        layout = self.layout
        prefs = self
        layout.label(text="Defaults for the MaterialX settings. Press "
                          "'Apply Preference Defaults' in 3D Viewport > USD Bake > "
                          "MaterialX Dev Settings to copy them into a scene.")
        col = layout.column(align=True)
        for name in ("default_node_mode", "default_res", "default_convert_mode",
                     "default_frame_mode", "default_principled_target",
                     "default_use_houdini_ramp", "default_osl_subsurface_mode",
                     "default_invert_specular_weight",
                     "default_uv_by_texcoord_index", "default_geomprop_uv_in_bake",
                     "default_ignore_uv_requirement", "default_wide_nodes",
                     "default_node_width", "default_library_source"):
            col.prop(self, name)
        if self.default_library_source == 'CUSTOM':
            col.prop(self, "default_library_paths")
        elif self.default_library_source == 'HOUDINI':
            row = col.row(align=True)
            row.prop(self, "default_houdini_library_path")
            find_op = row.operator("mtlx.find_houdini", text="Find", icon='VIEWZOOM')
            find_op.target = 'PREFS'
            if not _mtlx_find_houdini_library_dir(self.default_houdini_library_path):
                col.label(
                    text="Houdini not found - pick folder or click Find (using bundled)",
                    icon='ERROR')
                col.label(
                    text=r"e.g. C:\Houdini\houdini\materialx\libraries",
                    icon='INFO')
        col.operator("mtlx.refresh_nodes", icon='FILE_REFRESH')
        layout.label(text="No OSL (bake) only")
        col = layout.column(align=True)
        for name in ("default_viewport_downgrade", "default_transmission_uses_color",
                     "default_lock_unsupported", "default_texture_storage",
                     "default_auto_update_materialx"):
            col.prop(self, name)
        layout.separator()
        tbox = layout.box()
        tbox.label(text="Missing texture search")
        tbox.prop(prefs, "default_image_search_recursive")
        layout.label(text="Export defaults (copied by Export > Preference Defaults)")
        col = layout.column(align=True)
        for name in ("default_export_y_up", "default_export_bake_whole_graph",
                     "default_export_export_lights",
                     "default_export_export_world", "default_export_export_cameras",
                     "default_export_relative_textures", "default_export_copy_textures",
                     "default_export_create_missing_uv",
                     "default_export_embed_network", "default_export_frame_range"):
            col.prop(self, name)
        row = col.row(align=True)
        row.enabled = self.default_export_frame_range == 'CUSTOM'
        row.prop(self, "default_export_frame_start")
        row.prop(self, "default_export_frame_end")
        layout.separator()
        layout.label(text="Import defaults")
        col = layout.column(align=True)
        col.prop(self, "default_import_light_intensity_scale")
        layout.separator()
        layout.operator("usdbake.reset_prefs", icon='LOOP_BACK')
        layout.separator()
        layout.operator("usdbake.show_manager", icon='PREFERENCES')


class USDBAKE_OT_show_manager(bpy.types.Operator):
    bl_idname = "usdbake.show_manager"
    bl_label = "Open Extensions list (Uninstall is there)"
    bl_description = (
        "Switches Preferences to the Extensions (or Add-ons) list, where "
        "Blender's own Remove / Uninstall button for this add-on is")

    def execute(self, context):
        section = 'EXTENSIONS' if (__package__ or "").startswith("bl_ext") else 'ADDONS'
        try:
            context.preferences.active_section = section
        except (TypeError, AttributeError):
            context.preferences.active_section = 'ADDONS'
        return {'FINISHED'}


class USDBAKE_OT_reset_prefs(bpy.types.Operator):
    bl_idname = "usdbake.reset_prefs"
    bl_label = "Factory Reset Defaults"
    bl_description = "Reset every default in these preferences to its factory value"

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        global _RELOADING_LIBRARY
        prefs = _mtlx_prefs()
        if prefs is None:
            self.report({'ERROR'}, "Add-on preferences not available")
            return {'CANCELLED'}
        _RELOADING_LIBRARY = True
        try:
            for prop in prefs.bl_rna.properties:
                if prop.identifier.startswith("default_"):
                    prefs.property_unset(prop.identifier)
        finally:
            _RELOADING_LIBRARY = False
        _mtlx_prefs_library_changed(prefs, context)
        self.report({'INFO'}, "Add-on defaults reset to factory values")
        return {'FINISHED'}


_MTLX_APPLY_KEYS = (
    "node_mode", "res", "viewport_downgrade", "convert_mode", "frame_mode",
    "principled_target", "use_houdini_ramp", "invert_specular_weight",
    "uv_by_texcoord_index", "geomprop_uv_in_bake", "ignore_uv_requirement",
    "transmission_uses_color", "lock_unsupported", "wide_nodes",
    "node_width", "texture_storage", "auto_update_materialx")


class USDBAKE_OT_apply_prefs(bpy.types.Operator):
    bl_idname = "usdbake.apply_prefs"
    bl_label = "Apply Preference Defaults"
    bl_description = "Copy the Add-on Preferences defaults into this scene"

    def execute(self, context):
        global _RELOADING_LIBRARY
        prefs = _mtlx_prefs()
        if prefs is None:
            self.report({'ERROR'}, "Add-on preferences not available")
            return {'CANCELLED'}
        settings = context.scene.usdbake
        for key in _MTLX_APPLY_KEYS:
            setattr(settings, key, getattr(prefs, "default_" + key))
        osl_props = getattr(context.scene, "mtlx_osl_props", None)
        if osl_props is not None:
            osl_props.subsurface_mode = prefs.default_osl_subsurface_mode
        mtlx_import = getattr(context.scene, "mtlx_import", None)
        if mtlx_import is not None and hasattr(prefs, "default_import_light_intensity_scale"):
            mtlx_import.light_intensity_scale = prefs.default_import_light_intensity_scale
        lib_changed = (
            settings.mtlx_library_source != prefs.default_library_source
            or settings.mtlx_library_paths != prefs.default_library_paths
            or settings.houdini_library_path != prefs.default_houdini_library_path)
        _RELOADING_LIBRARY = True
        try:
            settings.mtlx_library_source = prefs.default_library_source
            settings.mtlx_library_paths = prefs.default_library_paths
            settings.houdini_library_path = prefs.default_houdini_library_path
        finally:
            _RELOADING_LIBRARY = False
        if lib_changed:
            _mtlx_library_changed(settings, context)
        self.report({'INFO'}, "Preference defaults applied to this scene")
        return {'FINISHED'}


class MTLX_OT_find_houdini(bpy.types.Operator):
    bl_idname = "mtlx.find_houdini"
    bl_label = "Find Houdini Install"
    bl_description = (
        "Find MaterialX libraries inside the selected Houdini folder or "
        "auto-detect a local Houdini installation (e.g. "
        r"C:\Houdini\houdini\materialx\libraries)")

    target: bpy.props.EnumProperty(
        items=[('SCENE', "Scene", ""), ('PREFS', "Preferences", "")],
        default='SCENE',
        options={'HIDDEN'})

    def execute(self, context):
        global _RELOADING_LIBRARY
        prefs = _mtlx_prefs()
        scene = getattr(context, "scene", None)
        settings = getattr(scene, "usdbake", None) if scene is not None else None
        if self.target == 'PREFS' and prefs is None:
            self.report({'ERROR'}, "Add-on preferences not available")
            return {'CANCELLED'}

        current_path = (
            prefs.default_houdini_library_path
            if self.target == 'PREFS' and prefs is not None
            else getattr(settings, "houdini_library_path", ""))
        found = ""
        if (current_path or "").strip():
            found = _mtlx_find_houdini_library_dir(current_path)
        if not found:
            found = _mtlx_find_houdini_library_dir()

        _RELOADING_LIBRARY = True
        try:
            if prefs is not None:
                prefs.default_library_source = 'HOUDINI'
                if found:
                    prefs.default_houdini_library_path = found
                _sync_library_to_scenes(prefs)
            elif settings is not None:
                settings.mtlx_library_source = 'HOUDINI'
                if found:
                    settings.houdini_library_path = found
        finally:
            _RELOADING_LIBRARY = False

        if found:
            _reload_library_and_osl(context, found, status_target=settings)
            _mtlx_redraw_all()
            self.report({'INFO'}, "Found Houdini MaterialX libraries: %s" % found)
        else:
            fallback_setting = (
                _mtlx_library_setting(settings) if settings is not None
                else _mtlx_resolve_library_setting(
                    prefs.default_library_source,
                    prefs.default_library_paths,
                    prefs.default_houdini_library_path)
                if prefs is not None else "")
            _reload_library_and_osl(context, fallback_setting, status_target=settings)
            _mtlx_redraw_all()
            self.report(
                {'WARNING'},
                "Houdini MaterialX libraries not found. Pick your Houdini "
                r"folder (e.g. C:\Houdini\houdini\materialx\libraries)")
        return {'FINISHED'}


class NODE_MT_mtlx_osl_root(bpy.types.Menu):
    bl_idname = "NODE_MT_mtlx_osl_root"
    bl_label = "MaterialX OSL Nodes"

    def draw(self, context):
        layout = self.layout
        layout.operator_context = "INVOKE_DEFAULT"
        groups = _osl_runtime._RUNTIME.get("mtlx_osl_group_ids", [])
        if not groups:
            layout.label(text="No MaterialX definitions loaded")
            return
        for idname, title in groups:
            layout.menu(idname, text=title)


def _draw_library_source(col, settings):
    col.prop(settings, "mtlx_library_source", text="Library")
    if settings.mtlx_library_source == 'CUSTOM':
        col.prop(settings, "mtlx_library_paths", text="Folder")
    elif settings.mtlx_library_source == 'HOUDINI':
        row = col.row(align=True)
        row.prop(settings, "houdini_library_path", text="Houdini")
        find_op = row.operator("mtlx.find_houdini", text="Find", icon='VIEWZOOM')
        find_op.target = 'SCENE'
        resolved = _mtlx_find_houdini_library_dir(
            getattr(settings, "houdini_library_path", ""))
        if not resolved:
            col.label(
                text="Houdini not found - pick folder or click Find (using bundled)",
                icon='ERROR')
            col.label(
                text=r"e.g. C:\Houdini\houdini\materialx\libraries",
                icon='INFO')
    used = _mtlx_library_scan_roots(_mtlx_library_setting(settings))
    if settings.mtlx_library_source == 'BLENDER' and not _mtlx_blender_library_dir():
        col.label(text="Blender's folder not found - using add-on libraries",
                  icon='ERROR')
    col.label(text=(used[0] if used else "(no library folder)"), icon='FILE_FOLDER')




def _draw_mtlx_settings_all(layout, settings):
    """MaterialX Settings panel contents (export, UV, ramp, width, convert, and OSL subsurface)."""
    col = layout.column(align=True)
    col.prop(settings, "invert_specular_weight")
    col.prop(settings, "uv_by_texcoord_index")
    col.prop(settings, "wide_nodes")
    row = col.row()
    row.enabled = settings.wide_nodes
    row.prop(settings, "node_width")
    box = col.box()
    box.label(text="ColorRamp Export Mode")
    box.prop(
        settings, "use_houdini_ramp", toggle=True,
        text="Houdini (huniformramp)" if settings.use_houdini_ramp
        else "Standard (ND_ramp)")
    if settings.use_houdini_ramp:
        box.label(text="Houdini-only: # MtlX Huniformramp / Hinvlinear", icon='INFO')
    else:
        box.label(text="Standard ND_ramp - works in Unreal Engine", icon='CHECKMARK')

    layout.separator()
    conv = layout.column(align=True)
    conv.prop(settings, "convert_mode")
    if is_osl():
        conv.label(text="Live OSL: the viewport needs no convert nodes,", icon='INFO')
        conv.label(text="the export uses this setting.")
    conv.separator()
    conv.prop(settings, "geomprop_uv_in_bake")
    conv.prop(settings, "ignore_uv_requirement")

    if is_osl():
        props = getattr(getattr(bpy, "context", None), "scene", None)
        osl_props = getattr(props, "mtlx_osl_props", None)
        if osl_props is not None:
            sbox = layout.box()
            sbox.label(text="OSL Subsurface")
            sbox.prop(osl_props, "subsurface_mode")
            sbox.label(text="Now writing: %s" % gpu_safe_summary(bpy.context))
            if osl_props.subsurface_mode == "RANDOM_WALK":
                sbox.label(text="Real BSSRDF can crash Blender on GPU", icon='ERROR')


def _read_known_issues():
    path = Path(__file__).with_name("known_issues.txt")
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _draw_known_issues(layout, settings):
    """Sub-panel inside MaterialX Settings displaying notes from known_issues.txt."""
    text = _read_known_issues()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        layout.label(text="No known issues file found (known_issues.txt)", icon='INFO')
        return
    box = layout.box()
    for idx, line in enumerate(lines):
        if idx > 0:
            box.separator(factor=0.5)
        col = box.column(align=True)
        body = line[2:].strip() if line.startswith("- ") else line
        wrapped = textwrap.wrap(body, width=42) or [body]
        for w_idx, part in enumerate(wrapped):
            col.label(text=part, icon='INFO' if w_idx == 0 else 'NONE')


def _draw_no_osl_settings(layout, settings):
    """Sub-sub-panel inside MaterialX Settings for No OSL (bake) options."""
    sub = layout.column(align=True)
    sub.prop(settings, "transmission_uses_color")
    sub.prop(settings, "lock_unsupported")
    sub.prop(settings, "auto_update_materialx")
    sub.prop(settings, "viewport_downgrade")
    sub.label(text="Viewport bake: %d px (Final Resolution / scale, set in Export)" % _mtlx_viewport_resolution(settings))
    layout.separator()
    out_col = layout.column(align=True)
    out_col.prop(settings, "texture_storage")
    out_col.label(text="Other files: Blender temp folder only", icon='INFO')


def _draw_active(context, layout):
    active = _active_osl_node(context)
    layout.operator("node.mtlx_osl_regen_all", text="Regenerate all OSL nodes in this tree", icon="FILE_REFRESH")
    if active is not None and active.bl_idname in ("MTLX_OSL_Node", "ShaderNodeScript") and "mtlx_node_def" in active:
        box = layout.box()
        box.label(text="Active: %s" % active.get("mtlx_node_def"), icon="NODE")
        box.prop(active, "mtlx_variant", text="Variant (2D/3D, type)")
        if "mtlx_slots" not in active:
            box.label(text="Regenerate this node to show its option menus")
        shown_idents = set()
        for i, sl in enumerate(_slots(active)[:MAX_ENUM]):
            box.prop(active, "mtlx_e%d" % i, text=sl["label"])
            names = {_eid(v): str(lab) for v, lab in sl["items"]}
            box.label(text="   current: %s" % names.get(getattr(active, "mtlx_e%d" % i, ""), "?"))
            if sl.get("is_string"):
                shown_idents.add(sl.get("sock", ""))
        script = _inner_script(active)
        if script is not None and active.bl_idname == "MTLX_OSL_Node":
            raw_str = active.get("mtlx_string_inputs")
            if raw_str:
                try:
                    str_entries = json.loads(raw_str)
                except (TypeError, ValueError):
                    str_entries = []
                for entry in str_entries:
                    if isinstance(entry, dict):
                        ident, lbl = entry.get("ident", ""), entry.get("label", "")
                    else:
                        ident, lbl = str(entry), str(entry)
                    if not ident or ident in shown_idents:
                        continue
                    s_in = next((s for s in script.inputs if s.identifier == ident or s.name == ident), None)
                    if s_in is not None and hasattr(s_in, "default_value"):
                        box.prop(s_in, "default_value", text=lbl or ident)
        sub = active.get("mtlx_subsurface")
        if sub:
            box.label(text="Written as: " + _SSS_LABEL.get(sub, sub))
        box.operator("node.mtlx_osl_variant", text="Apply Variant (regenerate in place)", icon="FILE_REFRESH")
    else:
        layout.label(text="Select an OSL node to change its variant or options")


def _draw_osl_node_editor(context, layout, settings):
    try:
        lib = get_lib()
        if not lib.nd:
            box = layout.box()
            box.label(text="MaterialX library not found", icon="ERROR")
            box.label(text="Check the Library setting (MaterialX Dev Settings)")
            return
        cycles = getattr(context.scene, "cycles", None)
        layout.label(text="%d nodedefs | device: %s" % (len(lib.nd), getattr(cycles, "device", "?")))
    except Exception as error:
        layout.label(text="OSL library error: %s" % error, icon="ERROR")
        return
    if context.scene.render.engine != 'CYCLES':
        layout.label(text="Set Render Engine to Cycles (OSL)", icon="ERROR")
    row = layout.row(align=True)
    create = row.operator("mtlx.osl_create_material", text="OpenPBR Material", icon='MATERIAL')
    create.surface_type = "OPENPBR"
    create = row.operator("mtlx.osl_create_material", text="Standard Surface", icon='MATERIAL')
    create.surface_type = "STANDARD"
    col = layout.column(align=True)
    col.operator_context = "INVOKE_DEFAULT"
    col.operator("node.mtlx_osl_add", text="Add MaterialX OSL Node (search)", icon="VIEWZOOM")
    col.operator("wm.call_menu", text="Add MaterialX OSL Node (menu)", icon='NODE').name = "NODE_MT_mtlx_osl_root"
    if _active_shader_tree(context) is None:
        layout.label(text="Select an object with a material to add OSL nodes", icon='INFO')
    if settings.convert_mode == 'USER_HELP':
        layout.operator("node.mtlx_osl_insert_convert", icon='NODE')
    draw_nd_images(layout, context)
    _draw_active(context, layout)


def _make_subpanel(idname, label, space_type, parent_id, draw_function,
                   default_closed=True, only=None):
    """only: 'OSL' / 'LEGACY' limits the sub panel to that node system."""
    def draw(self, context):
        draw_function(self.layout, context.scene.usdbake)

    def poll(cls, context):
        if only is not None and (node_mode() != only):
            return False
        return True

    attrs = {
        "bl_idname": idname, "bl_label": label, "bl_space_type": space_type,
        "bl_region_type": 'UI', "bl_parent_id": parent_id, "draw": draw,
        "poll": classmethod(poll), "__module__": __name__,
    }
    if default_closed:
        attrs["bl_options"] = {'DEFAULT_CLOSED'}
    return type(idname, (bpy.types.Panel,), attrs)


class USDBAKE_PT_panel(bpy.types.Panel):
    bl_label = "USD MaterialX Bake"
    bl_idname = "USDBAKE_PT_panel"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "USD Bake"

    def draw(self, context):
        s = context.scene.usdbake
        layout = self.layout
        if is_osl():
            box = layout.box()
            box.label(text="Live OSL: MaterialX as OSL nodes")
            _draw_osl_node_editor(context, box, s)
            fix_col = box.column(align=True)
            fix_col.operator_context = "INVOKE_DEFAULT"
            fix_col.operator("node.mtlx_osl_fix", text="Fix OSL (toggle OSL and CPU/GPU)", icon="FILE_REFRESH")
        else:
            box = layout.box()
            box.label(text="Create MaterialX Surface")
            row = box.row(align=True)
            create = row.operator("mtlx.create_material", text="OpenPBR", icon='MATERIAL')
            create.surface_type = "OPENPBR"
            create = row.operator("mtlx.create_material", text="Standard Surface", icon='MATERIAL')
            create.surface_type = "STANDARD"
            box.operator("wm.call_menu", text="Add MaterialX Node", icon='NODE').name = (
                MTLX_MT_add_nodes.bl_idname)
            bake = box.operator("mtlx.bake_graph", text="Bake Active MaterialX", icon='RENDER_STILL')
            bake.all_scene = False
            bake = box.operator("mtlx.bake_graph", text="Bake All Scene MaterialX", icon='RENDER_ANIMATION')
            bake.all_scene = True
            box.label(text="Supports value, math, vector, mapping, ramp and image nodes")
        layout.label(text=s.status)


MTLX_PT_settings_view3d = _make_subpanel(
    "MTLX_PT_settings_view3d", "MaterialX Settings", 'VIEW_3D',
    "USDBAKE_PT_panel", _draw_mtlx_settings_all, default_closed=True)
MTLX_PT_known_issues_view3d = _make_subpanel(
    "MTLX_PT_known_issues_view3d", "Known Issues", 'VIEW_3D',
    "MTLX_PT_settings_view3d", _draw_known_issues, default_closed=True)
MTLX_PT_no_osl_settings_view3d = _make_subpanel(
    "MTLX_PT_no_osl_settings_view3d", "No OSL Settings", 'VIEW_3D',
    "MTLX_PT_settings_view3d", _draw_no_osl_settings, default_closed=True)


def purge_old():
    """Unregister every leftover panel in the 'USD Bake' or 'MaterialX' tabs."""
    stale = []
    for n in dir(bpy.types):
        try:
            c = getattr(bpy.types, n)
        except Exception:
            continue
        if not (isinstance(c, type) and issubclass(c, bpy.types.Panel)):
            continue
        cat = getattr(c, "bl_category", "")
        bid = getattr(c, "bl_idname", "")
        if (cat in ("USD Bake", "MaterialX")
                or bid.startswith(("MTLX_PT_", "MTLXEXPORT_PT_", "MTLXIMPORT_PT_", "USDBAKE_PT_"))):
            stale.append(c)
    for c in stale:
        try:
            bpy.utils.unregister_class(c)
        except Exception:
            pass


def _draw_dev_extra(layout, settings):
    box = layout.box()
    box.label(text="Node System")
    box.prop(settings, "node_mode", expand=True)
    col = layout.column(align=True)
    _draw_library_source(col, settings)
    col.operator("mtlx.refresh_nodes", icon='FILE_REFRESH')
    col.prop(settings, "frame_mode")
    layout.operator("usdbake.apply_prefs", icon='PREFERENCES')

    scene = getattr(getattr(bpy, "context", None), "scene", None)
    osl_props = getattr(scene, "mtlx_osl_props", None) if scene is not None else None
    if osl_props is not None:
        layout.separator()
        batch = layout.box()
        batch.label(text="OSL Batch Compile & Test")
        bcol = batch.column(align=True)
        bcol.operator_context = "INVOKE_DEFAULT"
        bcol.operator("node.mtlx_osl_generate_all", text="Generate & Test ALL", icon="FILE_SCRIPT")
        bcol.operator("node.mtlx_osl_open_log", text="Open Batch Log", icon="TEXT")
        batch.prop(osl_props, "scope")
        batch.prop(osl_props, "output_dir")
        batch.prop(osl_props, "compile_test")
        batch.label(text=osl_props.status)


MTLX_PT_dev_view3d = _make_subpanel(
    "MTLX_PT_dev_view3d", "MaterialX Dev Settings", 'VIEW_3D',
    "USDBAKE_PT_panel", _draw_dev_extra, default_closed=True)


classes = (
    MTLXNodeSocket,
    MTLX_OSL_Node,
    MTLX_OT_add_compatible_node,
    MTLXMaterialOutputNode,
    USDBAKE_Props,
    MTLX_OSL_Props,
    MTLX_Prefs,
    USDBAKE_OT_apply_prefs,
    USDBAKE_OT_reset_prefs,
    USDBAKE_OT_show_manager,
    MTLX_OT_find_houdini,
    MTLX_MT_add_nodes,
    MTLX_OT_refresh_nodes,
    MTLX_OT_create_material,
    MTLX_OT_bake_graph,
    NODE_OT_mtlx_osl_add,
    NODE_OT_mtlx_osl_place,
    NODE_OT_mtlx_osl_variant,
    NODE_OT_mtlx_osl_pick_variant,
    NODE_OT_mtlx_osl_regen_all,
    NODE_OT_mtlx_osl_fix,
    NODE_OT_mtlx_osl_generate_all,
    NODE_OT_mtlx_osl_open_log,
    NODE_OT_mtlx_osl_insert_convert,
    NODE_OT_mtlx_osl_check_image_files,
    NODE_OT_mtlx_image_find_folder,
    NODE_OT_mtlx_image_relink_file,
    NODE_OT_mtlx_image_use_file,
    NODE_OT_mtlx_image_select_node,
    NODE_OT_mtlx_image_to_blender,
    MTLX_OT_osl_create_material,
    NODE_MT_mtlx_osl_root,
    USDBAKE_PT_panel,
) + tuple(TEX_MENU_CLASSES)

# Subpanels registered after extensions so the 3D Viewport order is:
# Export -> Import -> MaterialX Settings (with Known Issues, No OSL Settings) -> MaterialX Dev Settings
_SUBPANELS = (
    MTLX_PT_settings_view3d,
    MTLX_PT_known_issues_view3d,
    MTLX_PT_no_osl_settings_view3d,
    MTLX_PT_dev_view3d,
)


def _register_class(c):
    if c is MTLXNodeSocket:
        if bpy.types.NodeSocket.bl_rna_get_subclass_py(
                MTLXNodeSocket.bl_idname, None) is not None:
            return
    else:
        base_type = c.__bases__[0]
        class_id = getattr(c, "bl_idname", c.__name__)
        existing = getattr(bpy.types, c.__name__, None)
        if existing is None:
            existing = base_type.bl_rna_get_subclass_py(class_id, None)
        if existing is not None:
            bpy.utils.unregister_class(existing)
    bpy.utils.register_class(c)


def _sync_mode_on_load(*_args):
    global _RELOADING_LIBRARY
    node_mode()
    scene = getattr(bpy.context, "scene", None)
    settings = getattr(scene, "usdbake", None) if scene is not None else None
    prefs = _mtlx_prefs()
    if prefs is not None:
        _RELOADING_LIBRARY = True
        try:
            _sync_library_to_scenes(prefs)
        finally:
            _RELOADING_LIBRARY = False
    if settings is not None:
        state._MTLX_USE_HOUDINI_RAMP = bool(getattr(settings, "use_houdini_ramp", False))
        lib = _osl_runtime.state._LIB
        if lib is not None and getattr(lib, "roots", None) != current_library_roots():
            _mtlx_library_changed(settings, bpy.context)


def register():
    global _RELOADING_LIBRARY
    purge_old()
    for c in classes:
        _register_class(c)
    bpy.types.Scene.usdbake = bpy.props.PointerProperty(type=USDBAKE_Props)
    bpy.types.Scene.mtlx_osl_props = bpy.props.PointerProperty(type=MTLX_OSL_Props)
    prefs = _mtlx_prefs()
    if prefs is not None:
        _RELOADING_LIBRARY = True
        try:
            _sync_library_to_scenes(prefs)
        finally:
            _RELOADING_LIBRARY = False
    state.NODE_MODE = prefs.default_node_mode if prefs is not None else "OSL"
    callbacks = _mtlx_menu_callbacks()
    for key, function in (("node_add", _mtlx_tree_menu), ("osl_node_add", _osl_tree_menu)):
        previous = callbacks.get(key)
        if previous is not None:
            try:
                bpy.types.NODE_MT_add.remove(previous)
            except (RuntimeError, ValueError):
                pass
        bpy.types.NODE_MT_add.append(function)
        callbacks[key] = function
    try:
        _mtlx_register_node_defs(
            _mtlx_resolve_library_setting(
                prefs.default_library_source, prefs.default_library_paths,
                getattr(prefs, "default_houdini_library_path", ""))
            if prefs is not None else _mtlx_resolve_library_setting(
                'ADDON', _MTLX_DEFAULT_LIBRARY_PATHS))
    except (OSError, RuntimeError, ValueError) as error:
        print("MaterialX node library scan failed:", error)
    try:
        _osl_runtime.register_dynamic()
    except Exception as error:
        print("MaterialX OSL nodes failed to register:", error)
    previous_timer = callbacks.pop("auto_update_timer", None)
    if (previous_timer is not None
            and bpy.app.timers.is_registered(previous_timer)):
        bpy.app.timers.unregister(previous_timer)
    state._MTLX_AUTO_UPDATE_QUEUE.clear()
    state._MTLX_BAKE_RUNNING = False
    state._MTLX_GRAPH_FINGERPRINTS.clear()
    state._MTLX_GRAPH_STATES.clear()
    scene = getattr(bpy.context, "scene", None)
    if scene is not None:
        settings = scene.usdbake
        for material in bpy.data.materials:
            if (not material.use_nodes or material.node_tree is None
                    or not _mtlx_surface_roots(material)
                    or not any(node.get("materialx_translated_group")
                               for node in material.node_tree.nodes)):
                continue
            try:
                graph_state = _mtlx_material_graph_state(material, settings)
                state._MTLX_GRAPH_STATES[material.as_pointer()] = graph_state
                state._MTLX_GRAPH_FINGERPRINTS[material.as_pointer()] = (
                    graph_state["fingerprint"])
            except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
                print("MaterialX auto-update baseline skipped for %s: %s" % (material.name, error))
    if bpy.app.timers.is_registered(_mtlx_user_convert_poll):
        bpy.app.timers.unregister(_mtlx_user_convert_poll)
    bpy.app.timers.register(_mtlx_user_convert_poll, first_interval=0.5, persistent=True)
    bpy.app.timers.register(_mtlx_auto_update_poll, first_interval=0.2, persistent=True)
    callbacks["auto_update_timer"] = _mtlx_auto_update_poll
    if _sync_mode_on_load not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_sync_mode_on_load)
    register_extensions(_api)
    for c in _SUBPANELS:
        _register_class(c)


def unregister():
    for c in reversed(_SUBPANELS):
        try:
            bpy.utils.unregister_class(c)
        except RuntimeError:
            pass
    unregister_extensions()
    purge_old()
    callbacks = _mtlx_menu_callbacks()
    for key in ("node_add", "osl_node_add"):
        function = callbacks.pop(key, None)
        if function is not None:
            try:
                bpy.types.NODE_MT_add.remove(function)
            except (RuntimeError, ValueError):
                pass
    timer = callbacks.pop("auto_update_timer", None)
    if timer is not None and bpy.app.timers.is_registered(timer):
        bpy.app.timers.unregister(timer)
    if _sync_mode_on_load in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_sync_mode_on_load)
    state._MTLX_AUTO_UPDATE_QUEUE.clear()
    state._MTLX_BAKE_RUNNING = False
    _osl_runtime.unregister_dynamic()
    _mtlx_unregister_node_defs()
    for attr in ("usdbake", "mtlx_osl_props"):
        if hasattr(bpy.types.Scene, attr):
            delattr(bpy.types.Scene, attr)
    for c in reversed(classes):
        if c is MTLXNodeSocket:
            continue
        try:
            bpy.utils.unregister_class(c)
        except RuntimeError:
            pass

