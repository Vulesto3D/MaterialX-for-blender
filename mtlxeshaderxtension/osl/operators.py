"""osl/operators"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from ..common.nodewidth import _mtlx_apply_new_node_width
from ..legacy.roots import _mtlx_find_active_material
from .families import _is_family, family_variants, node_items
from .mtlxlib import write_log
from .nodes import _apply_script, _rewrite_osl_nodes, gpu_safe_for
from .slots import _pick_items


def _active_shader_tree(context):
    sd = getattr(context, "space_data", None)
    if (sd is not None and getattr(sd, "type", "") == "NODE_EDITOR"
            and getattr(sd, "tree_type", "") == "ShaderNodeTree"
            and getattr(sd, "edit_tree", None) is not None):
        return sd.edit_tree
    screen = getattr(context, "screen", None)
    if screen is not None:
        for area in getattr(screen, "areas", ()):
            if area.type != "NODE_EDITOR":
                continue
            space = area.spaces.active if getattr(area, "spaces", None) else None
            if (space is not None
                    and getattr(space, "tree_type", "") == "ShaderNodeTree"
                    and getattr(space, "edit_tree", None) is not None):
                return space.edit_tree
    mat = _mtlx_find_active_material(context)
    if mat is not None and mat.use_nodes and mat.node_tree is not None:
        return mat.node_tree
    return None


def _active_osl_node(context):
    node = getattr(context, "active_node", None)
    if node is not None and node.bl_idname in ("MTLX_OSL_Node", "ShaderNodeScript") and "mtlx_node_def" in node:
        return node
    tree = _active_shader_tree(context)
    if tree is None:
        return None
    node = getattr(tree.nodes, "active", None)
    if node is not None and node.bl_idname in ("MTLX_OSL_Node", "ShaderNodeScript") and "mtlx_node_def" in node:
        return node
    for candidate in tree.nodes:
        if getattr(candidate, "select", False) and candidate.bl_idname in ("MTLX_OSL_Node", "ShaderNodeScript") and "mtlx_node_def" in candidate:
            return candidate
    return None


def _cursor_location(context, tree):
    sd = getattr(context, "space_data", None)
    if (sd is not None and getattr(sd, "type", "") == "NODE_EDITOR"
            and getattr(sd, "edit_tree", None) == tree):
        return tuple(sd.cursor_location)
    screen = getattr(context, "screen", None)
    if screen is not None:
        for area in getattr(screen, "areas", ()):
            if area.type != "NODE_EDITOR":
                continue
            space = area.spaces.active if getattr(area, "spaces", None) else None
            if space is not None and getattr(space, "edit_tree", None) == tree:
                return tuple(space.cursor_location)
    active = getattr(tree.nodes, "active", None)
    if active is not None:
        return (active.location.x - 260.0, active.location.y)
    return (-200.0, 0.0)


class NODE_OT_mtlx_osl_add(bpy.types.Operator):
    """Add a MaterialX node as an OSL Script node (generated from the MaterialX library)"""
    bl_idname = "node.mtlx_osl_add"
    bl_label = "Add MaterialX OSL Node"
    bl_options = {"REGISTER", "UNDO"}
    bl_property = "nodedef"
    nodedef: bpy.props.EnumProperty(name="Node", items=node_items)

    @classmethod
    def poll(cls, context):
        return _active_shader_tree(context) is not None

    def invoke(self, context, event):
        context.window_manager.invoke_search_popup(self)
        return {"FINISHED"}

    def execute(self, context):
        if _is_family(self.nodedef) and len(family_variants(self.nodedef)) > 1:
            bpy.ops.node.mtlx_osl_pick_variant("INVOKE_DEFAULT", nodedef=self.nodedef)
            return {"FINISHED"}
        tree = _active_shader_tree(context)
        if tree is None:
            self.report({"ERROR"}, "No active shader node tree")
            return {"CANCELLED"}
        log = [f"\n--- {datetime.now():%H:%M:%S} | add {self.nodedef} ---"]
        for n in tree.nodes:
            n.select = False
        node = tree.nodes.new("MTLX_OSL_Node")
        node.location = _cursor_location(context, tree)
        _mtlx_apply_new_node_width(node)
        _apply_script(context, node, self.nodedef, log, self)
        write_log(log, sync_blend=True)
        return {"FINISHED"}


class NODE_OT_mtlx_osl_pick_variant(bpy.types.Operator):
    """Choose the variant of a MaterialX family (2D or 3D, value type) before placing it"""
    bl_idname = "node.mtlx_osl_pick_variant"
    bl_label = "MaterialX OSL Variant"
    bl_options = {"REGISTER", "UNDO"}
    nodedef: bpy.props.StringProperty(options={"HIDDEN"})
    variant: bpy.props.EnumProperty(name="Variant", items=_pick_items)

    @classmethod
    def poll(cls, context):
        return _active_shader_tree(context) is not None

    def invoke(self, context, event):
        names = family_variants(self.nodedef)
        self.variant = self.nodedef if self.nodedef in names else names[0]
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        self.layout.prop(self, "variant", text="Variant")

    def execute(self, context):
        return _place_node(self, context, self.variant)


class NODE_OT_mtlx_osl_regen_all(bpy.types.Operator):
    """Regenerate every MaterialX OSL node in this node tree (applies Subsurface and option changes)"""
    bl_idname = "node.mtlx_osl_regen_all"
    bl_label = "Regenerate all OSL nodes"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _active_shader_tree(context) is not None

    def execute(self, context):
        tree = _active_shader_tree(context)
        if tree is None:
            self.report({"ERROR"}, "No active shader node tree")
            return {"CANCELLED"}
        targets = [n for n in tree.nodes if n.bl_idname in ("MTLX_OSL_Node", "ShaderNodeScript") and "mtlx_node_def" in n]
        log = [f"\n--- {datetime.now():%H:%M:%S} | regenerate {len(targets)} OSL nodes ---"]
        for node in targets:
            tree.nodes.active = node
            _apply_script(context, node, node.get("mtlx_node_def"), log, self, preserve_values=True)
        write_log(log, sync_blend=True)
        self.report({"INFO"}, f"regenerated {len(targets)} OSL nodes")
        return {"FINISHED"}


class NODE_OT_mtlx_osl_place(bpy.types.Operator):
    """Place one MaterialX node as an OSL Script node, named ND_<node>"""
    bl_idname = "node.mtlx_osl_place"
    bl_label = "Place MaterialX OSL Node"
    bl_options = {"REGISTER", "UNDO"}
    nodedef: bpy.props.StringProperty()

    @classmethod
    def poll(cls, context):
        return _active_shader_tree(context) is not None

    def execute(self, context):
        return _place_node(self, context, self.nodedef)


def _place_node(op, context, nodedef):
    tree = _active_shader_tree(context)
    if tree is None:
        op.report({"ERROR"}, "No active shader node tree")
        return {"CANCELLED"}
    log = [f"\n--- {datetime.now():%H:%M:%S} | place {nodedef} ---"]
    for n in tree.nodes:
        n.select = False
    node = tree.nodes.new("MTLX_OSL_Node")
    node.location = _cursor_location(context, tree)
    _mtlx_apply_new_node_width(node)
    _apply_script(context, node, nodedef, log, op)
    write_log(log, sync_blend=True)
    return {"FINISHED"}


class NODE_OT_mtlx_osl_variant(bpy.types.Operator):
    """Rebuild the active MaterialX OSL node as the variant chosen in the sidebar, in place"""
    bl_idname = "node.mtlx_osl_variant"
    bl_label = "Apply Variant"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _active_osl_node(context) is not None

    def execute(self, context):
        node = _active_osl_node(context)
        if node is None:
            self.report({"ERROR"}, "No active MaterialX OSL node")
            return {"CANCELLED"}
        target = node.mtlx_variant
        log = [f"\n--- {datetime.now():%H:%M:%S} | variant {node.get('mtlx_node_def')} -> {target} ---"]
        _apply_script(context, node, target, log, self, preserve_values=True)
        write_log(log, sync_blend=True)
        return {"FINISHED"}


_FIX = {}


def _fix_osl_step1():
    """Step 1: device to CPU and Open Shading Language off."""
    cy = bpy.context.scene.cycles
    cy.device = "CPU"
    cy.shading_system = False
    return None


def _fix_osl_step2():
    """Step 2: Open Shading Language on, device back to what it was."""
    cy = bpy.context.scene.cycles
    cy.shading_system = True
    cy.device = _FIX.get("device", "CPU")
    return None


def _fix_osl_step3():
    """Step 3: rewrite every OSL node so it compiles again on the restored device."""
    n = _rewrite_osl_nodes(gpu_safe_for(bpy.context), update_sockets=True)
    write_log([f"Fix OSL: toggled Open Shading Language and device, rewrote {n} OSL nodes"], sync_blend=False)
    return None


class NODE_OT_mtlx_osl_fix(bpy.types.Operator):
    """Reset Cycles OSL: switch the device to CPU and OSL off, then OSL on and the device back, then rewrite the nodes"""
    bl_idname = "node.mtlx_osl_fix"
    bl_label = "Fix OSL"
    bl_options = {"REGISTER"}

    def execute(self, context):
        _FIX["device"] = context.scene.cycles.device
        bpy.app.timers.register(_fix_osl_step1, first_interval=0.0)
        bpy.app.timers.register(_fix_osl_step2, first_interval=0.35)
        bpy.app.timers.register(_fix_osl_step3, first_interval=0.9)
        self.report({"INFO"}, "Fix OSL running: device and OSL toggled, nodes rewritten")
        return {"FINISHED"}


class MTLX_OT_osl_create_material(bpy.types.Operator):
    bl_idname = "mtlx.osl_create_material"
    bl_label = "Create MaterialX Material (OSL)"
    bl_description = "Create a material with an OpenPBR / Standard Surface OSL node on Material Output"
    bl_options = {"REGISTER", "UNDO"}
    surface_type: bpy.props.EnumProperty(
        name="Surface",
        items=(("OPENPBR", "OpenPBR", ""), ("STANDARD", "Standard Surface", "")),
        default="OPENPBR")

    def execute(self, context):
        from .materials import create_surface_material
        material = create_surface_material(context, self.surface_type, self)
        if material is None:
            return {"CANCELLED"}
        context.scene.usdbake.status = "Created MaterialX material: " + material.name
        return {"FINISHED"}


class NODE_OT_mtlx_osl_insert_convert(bpy.types.Operator):
    bl_idname = "node.mtlx_osl_insert_convert"
    bl_label = "Insert Convert Nodes"
    bl_description = ("Convert Nodes = User (manual+help): put MaterialX convert nodes "
                      "on links whose MaterialX types differ (the export needs them)")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return _active_shader_tree(context) is not None

    def execute(self, context):
        from .convert import insert_convert_nodes
        tree = _active_shader_tree(context)
        if tree is None:
            self.report({"ERROR"}, "No active shader node tree")
            return {"CANCELLED"}
        count = insert_convert_nodes(context, tree)
        self.report({"INFO"}, "Inserted %d convert node(s)" % count)
        return {"FINISHED"}


# ---- ND image textures: check, per-texture menus, folder search, relink ----
# Results of the last check. The N panel and the per-texture menus both read this
# list, so row N, menu N and the operators always refer to the same texture.
_IMG_CACHE = []
_IMG_STATE = {"checked": False}
MAX_TEX_MENUS = 40
from .image_paths import basename_any, dirname_any
_PICK = {"folder": "", "files": []}  # image files in the last searched folder
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".exr", ".hdr", ".bmp", ".tga", ".tx", ".webp")


def _list_image_files(folder, recursive):
    out = []
    if recursive:
        for root, _dirs, files in os.walk(folder):
            out += [os.path.join(root, f) for f in files if f.lower().endswith(IMAGE_EXTS)]
    else:
        out = [os.path.join(folder, f) for f in os.listdir(folder)
               if f.lower().endswith(IMAGE_EXTS) and os.path.isfile(os.path.join(folder, f))]
    return sorted(out, key=lambda x: x.lower())[:200]


def _image_owner(tree, mat):
    if mat is not None:
        return ("MAT", mat.name)
    return ("NG", tree.name)


def _image_lib():
    from .families import get_lib
    try:
        return get_lib()
    except Exception:
        return None


def _image_prefs_recursive():
    from ..common.paths import _mtlx_prefs
    prefs = _mtlx_prefs()
    return bool(getattr(prefs, "default_image_search_recursive", True)) if prefs is not None else True


def _refresh_image_cache():
    """Scan every ND image node once and store what is missing in _IMG_CACHE."""
    from .image_paths import find_missing_image_files
    _IMG_CACHE.clear()
    by_key = {}
    for item in find_missing_image_files(lib=_image_lib(), only_nd_image=True):
        kind, owner = _image_owner(item["tree"], item["material"])
        node = item["node"]
        entry = {
            "kind": kind, "owner": owner, "node": node.name,
            "socket": item["input"], "path": item["path"] or "",
            "label": item["label"] or item["input"],
            "nd": node.get("mtlx_node_def") or "",
            "ident": getattr(item["socket"], "identifier", ""),
        }
        key = (kind, owner, node.name, item["input"])
        old = by_key.get(key)
        if old is None:
            by_key[key] = entry
            _IMG_CACHE.append(entry)
        elif not old["path"] and entry["path"]:  # same input listed twice: keep the one with a path
            old.update(entry)
    _IMG_STATE["checked"] = True
    return len(_IMG_CACHE)


def _resolve_image_socket(kind, owner, node_name, socket_name):
    """Find the live socket for one cached texture entry (stateless lookup by names)."""
    from .image_paths import collect_image_nodes
    for mat, tree, node, sock, mname, _label in collect_image_nodes(lib=_image_lib(), only_nd_image=True):
        if _image_owner(tree, mat) == (kind, owner) and node.name == node_name and mname == socket_name:
            return node, sock
    return None, None


def _store_image_path(found_abs, old_path):
    """Store a found file the way the add-on stores texture paths (// relative when next to the .blend)."""
    from .image_paths import has_path_token, _replace_basename_preserving_pattern, to_blend_relative
    new_path = found_abs
    if isinstance(old_path, str) and has_path_token(old_path):
        new_path = _replace_basename_preserving_pattern(old_path, found_abs)
    try:
        if has_path_token(old_path) and os.path.isabs(new_path) and "<UDIM>" in new_path:
            rel = to_blend_relative(new_path.replace("<UDIM>", "1001"))
            if isinstance(rel, str) and rel.startswith("//"):
                dir_rel = dirname_any(rel)
                base = os.path.basename(new_path)
                new_path = (dir_rel.rstrip("/") + "/" + base) if dir_rel and dir_rel != "//" else ("//" + base)
            else:
                new_path = to_blend_relative(new_path)
        elif not has_path_token(new_path):
            new_path = to_blend_relative(new_path)
    except Exception:
        pass
    return new_path


def _mark_tags_dirty():
    try:
        for mat in bpy.data.materials:
            if mat.use_nodes and mat.node_tree:
                mat.node_tree.update_tag()
        for ng in bpy.data.node_groups:
            if not ng.get("mtlx_osl_internal"):
                ng.update_tag()
    except Exception:
        pass


def _fill_owner(op, entry):
    """Tell an operator which texture it works on (empty entry = all missing textures)."""
    op.owner_kind = entry["kind"] if entry else ""
    op.owner_name = entry["owner"] if entry else ""
    op.node_name = entry["node"] if entry else ""
    op.socket_name = entry["socket"] if entry else ""


class NODE_OT_mtlx_osl_check_image_files(bpy.types.Operator):
    """Scan ND image nodes for missing or unresolved texture files"""
    bl_idname = "node.mtlx_osl_check_image_files"
    bl_label = "Check Missing"
    bl_options = {"REGISTER"}

    def execute(self, context):
        count = _refresh_image_cache()
        log = [f"\n--- {datetime.now():%H:%M:%S} | check image files ---"]
        from .image_paths import collect_image_nodes, string_entries
        for _m, _t, _n, _s, _mn, _lb in collect_image_nodes(lib=_image_lib(), only_nd_image=True):
            log.append(f"  read {_n.name}.{_mn} ({_s.identifier}) = {getattr(_s, 'default_value', '')!r}; "
                       "string fields: " + ", ".join(f"{i}={getattr(x, 'default_value', '')!r}" for x, i, _l in string_entries(_n)))
            _p = str(getattr(_s, "default_value", "") or "")
            if "<udim>" in _p.lower():
                from .nodes import _inner_script, _udim_tile_files
                try:
                    _n._sync_geom_links()  # refresh the tile list the shader gets
                except Exception:
                    pass
                _tiles = _udim_tile_files(_p)
                _sc = _inner_script(_n)
                _sn = next((x for x in _sc.inputs if x.identifier == "_mtlx_udim_n"), None) if _sc else None
                if _sn is None:
                    _got = "no _mtlx_udim_n input: node not regenerated, press Regenerate all OSL nodes"
                else:
                    _pairs = []
                    for _k in range(int(_sn.default_value)):
                        _ts = next((x for x in _sc.inputs if x.identifier == f"_mtlx_udim_t{_k}"), None)
                        _fs = next((x for x in _sc.inputs if x.identifier == f"_mtlx_udim_f{_k}"), None)
                        _pairs.append(f"{int(_ts.default_value) if _ts else '?'}={getattr(_fs, 'default_value', '?')!r}")
                    _got = f"_mtlx_udim_n={int(_sn.default_value)} " + ", ".join(_pairs)
                log.append(f"    UDIM tiles on disk: {[t for t, _f in _tiles] or 'none'}; shader received: {_got}")
        for e in _IMG_CACHE:
            log.append(f"  MISSING: {_owner_label_text(e)} / node '{e['node']}' ({e['nd']}) "
                       f"input {e['socket']}: {e['path'] or '<empty>'}")
        msg = f"Missing image files: {count}" if count else "No missing image files on ND image nodes"
        log.append(msg)
        write_log(log, sync_blend=False)
        self.report({"WARNING"} if count else {"INFO"}, msg)
        return {"FINISHED"}


def _owner_label_text(e):
    return f"material '{e['owner']}'" if e["kind"] == "MAT" else f"node group '{e['owner']}'"


class NODE_OT_mtlx_image_find_folder(bpy.types.Operator):
    """Pick a folder and search it (and its subfolders, per Preferences) for the missing texture(s)"""
    bl_idname = "node.mtlx_image_find_folder"
    bl_label = "Find Missing in Folder"
    bl_options = {"REGISTER", "UNDO"}

    # Folder picker: only a 'directory' property (no file property) gives Blender's folder browser.
    # SKIP_SAVE: Blender must not remember the last folder, or invoke would skip the browser.
    directory: bpy.props.StringProperty(subtype='DIR_PATH', options={'SKIP_SAVE'})
    owner_kind: bpy.props.StringProperty(options={'HIDDEN'})
    owner_name: bpy.props.StringProperty(options={'HIDDEN'})
    node_name: bpy.props.StringProperty(options={'HIDDEN'})
    socket_name: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        from .image_paths import find_file_in_folder
        folder = os.path.normpath((self.directory or "").strip().strip('"'))
        if not os.path.isdir(folder):
            folder = os.path.dirname(folder)  # a file was picked: search its folder
        if not os.path.isdir(folder):
            self.report({"ERROR"}, "Select a folder to search")
            return {"CANCELLED"}

        _refresh_image_cache()  # always read the current paths, never a stale list
        if self.socket_name:
            targets = [e for e in _IMG_CACHE if (e["kind"], e["owner"], e["node"], e["socket"])
                       == (self.owner_kind, self.owner_name, self.node_name, self.socket_name)]
        else:
            targets = list(_IMG_CACHE)

        recursive = _image_prefs_recursive()
        log = [f"\n--- {datetime.now():%H:%M:%S} | find missing in folder: {folder} (subfolders: {recursive}) ---"]
        found_n, missing_n, empty_n = 0, 0, 0
        diag = ""
        report = []
        _PICK["folder"], _PICK["files"] = folder, _list_image_files(folder, recursive)
        for e in targets:
            name = basename_any(e["path"])
            log.append(f"  {e['node']}.{e['socket']}: stored path {e['path']!r} -> searching for file name "
                       f"{name!r} in {folder} (subfolders: {recursive})")
            if not name:
                from .image_paths import string_entries
                nd_node, _sk = _resolve_image_socket(e["kind"], e["owner"], e["node"], e["socket"])
                fields = ", ".join("%s=%r" % (i, getattr(x, "default_value", "")) for x, i, _l in string_entries(nd_node)) if nd_node else "node not found"
                log.append(f"    read from socket '{e['socket']}'; all string fields on this node: {fields}")
                diag = diag or f" [{e['node']} read socket {e.get('ident')!r}; fields: {fields}]"
                missing_n += 1
                empty_n += 1
                log.append(f"  empty path {e['node']}.{e['socket']}: pick a file from the list in its menu")
                continue
            found = find_file_in_folder(folder, name, old_path=e["path"], recursive=recursive)
            report.append(f"{name!r} (socket {e.get('ident') or e['socket']}): " + ("found" if found else "not in folder"))
            if not found:
                missing_n += 1
                stem = os.path.splitext(name)[0].lower()
                near = [os.path.relpath(f, folder) for f in _PICK["files"] if stem and stem in os.path.basename(f).lower()]
                log.append(f"  not found: {name!r} (matching is by exact file name, case-insensitive)")
                if near:
                    log.append("    similar names in folder: " + ", ".join(near[:10]))
                elif _PICK["files"]:
                    log.append("    image files in folder: " + ", ".join(os.path.relpath(f, folder) for f in _PICK["files"][:15]))
                continue
            node, sock = _resolve_image_socket(e["kind"], e["owner"], e["node"], e["socket"])
            if sock is None:
                missing_n += 1
                log.append(f"  node not found anymore: {e['node']}")
                continue
            new_path = _store_image_path(found, e["path"])
            sock.default_value = new_path
            found_n += 1
            log.append(f"  relinked {e['node']}.{e['socket']}: {e['path'] or '<empty>'} -> {new_path}")

        _mark_tags_dirty()
        _refresh_image_cache()
        n_files = len(_PICK["files"])
        log.append(f"  image files in folder: {n_files}")
        searched = ("; searched " + ", ".join(report)) if report else ""
        if empty_n:
            searched += f"; {empty_n} entr{'y' if empty_n == 1 else 'ies'} with empty path"
        msg = f"Found {found_n} texture(s) in folder{searched}"
        if n_files == 0:
            msg = f"No image files in {folder} - pick the folder that holds the textures"
        elif empty_n and not found_n:
            msg += f". Empty path: open its menu and choose one of the {n_files} files{diag[:300]}"
        elif missing_n and not report:
            msg += f", {missing_n} still missing"
        log.append(msg)
        write_log(log, sync_blend=False)
        self.report({"INFO"} if found_n else {"WARNING"}, msg)
        return {"FINISHED"} if (found_n or (empty_n and n_files)) else {"CANCELLED"}


class NODE_OT_mtlx_image_relink_file(bpy.types.Operator):
    """Pick a texture file and use it for this one missing texture"""
    bl_idname = "node.mtlx_image_relink_file"
    bl_label = "Relink From File"
    bl_options = {"REGISTER", "UNDO"}

    filepath: bpy.props.StringProperty(subtype='FILE_PATH', options={'SKIP_SAVE'})
    filter_glob: bpy.props.StringProperty(
        default="*.png;*.jpg;*.jpeg;*.tif;*.tiff;*.exr;*.hdr;*.bmp;*.tga;*.tx;*.webp", options={'HIDDEN'})
    owner_kind: bpy.props.StringProperty(options={'HIDDEN'})
    owner_name: bpy.props.StringProperty(options={'HIDDEN'})
    node_name: bpy.props.StringProperty(options={'HIDDEN'})
    socket_name: bpy.props.StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}

    def execute(self, context):
        chosen = os.path.normpath((self.filepath or "").strip().strip('"'))
        if not os.path.isfile(chosen):
            self.report({"ERROR"}, "Select a texture file")
            return {"CANCELLED"}
        node, sock = _resolve_image_socket(self.owner_kind, self.owner_name, self.node_name, self.socket_name)
        if sock is None:
            self.report({"ERROR"}, "That texture input no longer exists; run Check Missing again")
            return {"CANCELLED"}
        old = getattr(sock, "default_value", "") or ""
        new_path = _store_image_path(chosen, old if isinstance(old, str) else "")
        sock.default_value = new_path
        _mark_tags_dirty()
        _refresh_image_cache()
        msg = f"Set {node.name}.{self.socket_name} to {os.path.basename(chosen)}"
        write_log([f"\n--- {datetime.now():%H:%M:%S} | relink file ---", f"  {old or '<empty>'} -> {new_path}", msg],
                  sync_blend=False)
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class NODE_OT_mtlx_image_use_file(bpy.types.Operator):
    """Use this file from the searched folder for the texture it was listed under"""
    bl_idname = "node.mtlx_image_use_file"
    bl_label = "Use This File"
    bl_options = {"REGISTER", "UNDO"}

    filepath: bpy.props.StringProperty(options={'HIDDEN'})
    owner_kind: bpy.props.StringProperty(options={'HIDDEN'})
    owner_name: bpy.props.StringProperty(options={'HIDDEN'})
    node_name: bpy.props.StringProperty(options={'HIDDEN'})
    socket_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        node, sock = _resolve_image_socket(self.owner_kind, self.owner_name, self.node_name, self.socket_name)
        if sock is None or not os.path.isfile(self.filepath):
            self.report({"ERROR"}, "Texture or file no longer exists; run Check Missing again")
            return {"CANCELLED"}
        old = getattr(sock, "default_value", "") or ""
        new_path = _store_image_path(self.filepath, old if isinstance(old, str) else "")
        sock.default_value = new_path
        _mark_tags_dirty()
        _refresh_image_cache()
        msg = f"Set {node.name}.{self.socket_name} to {os.path.basename(self.filepath)}"
        write_log([f"\n--- {datetime.now():%H:%M:%S} | use file from folder ---", f"  {new_path}", msg],
                  sync_blend=False)
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class NODE_OT_mtlx_image_select_node(bpy.types.Operator):
    """Select this texture's node in its material and frame it in the Shader Editor"""
    bl_idname = "node.mtlx_image_select_node"
    bl_label = "Select Node"
    bl_options = {"REGISTER", "UNDO"}

    owner_kind: bpy.props.StringProperty(options={'HIDDEN'})
    owner_name: bpy.props.StringProperty(options={'HIDDEN'})
    node_name: bpy.props.StringProperty(options={'HIDDEN'})
    socket_name: bpy.props.StringProperty(options={'HIDDEN'})

    def execute(self, context):
        node, _sock = _resolve_image_socket(self.owner_kind, self.owner_name, self.node_name, self.socket_name)
        if node is None:
            self.report({"ERROR"}, "Node not found; run Check Missing again")
            return {"CANCELLED"}
        tree = (bpy.data.materials[self.owner_name].node_tree if self.owner_kind == "MAT"
                else bpy.data.node_groups[self.owner_name])
        for n in tree.nodes:
            n.select = False
        node.select = True
        tree.nodes.active = node
        if self.owner_kind == "MAT":
            for i, slot in enumerate(getattr(context.object, "material_slots", ()) if context.object else ()):
                if slot.material and slot.material.name == self.owner_name:
                    context.object.active_material_index = i
        for area in context.screen.areas:
            if area.type != "NODE_EDITOR":
                continue
            region = next((r for r in area.regions if r.type == "WINDOW"), None)
            if region is None:
                continue
            try:
                with context.temp_override(area=area, region=region):
                    bpy.ops.node.view_selected()
            except Exception:
                pass
            break
        self.report({"INFO"}, "Selected %s" % node.name)
        return {"FINISHED"}


_EXTENSION_OF_ADDRESS = {"periodic": "REPEAT", "clamp": "EXTEND", "constant": "CLIP", "mirror": "MIRROR"}
_INTERP_OF_FILTER = {"closest": "Closest", "linear": "Linear", "cubic": "Cubic"}
_NON_COLOR_TYPES = ("float", "vector2", "vector3", "vector4")


def _is_nd_image(node):
    return node.bl_idname == "MTLX_OSL_Node" and str(node.get("mtlx_node_def") or "").startswith("ND_image_")


def _udim_tiles(abs_path):
    """Tile numbers (1001, 1002, ...) of the files that match a path containing <UDIM>."""
    import re
    folder, pattern = os.path.split(abs_path)
    if not os.path.isdir(folder):
        return []
    rx = re.compile("^" + re.escape(pattern).replace(re.escape("<UDIM>"), r"(\d{4})") + "$", re.I)
    found = []
    for f in os.listdir(folder):
        m = rx.match(f)
        if m:
            found.append(int(m.group(1)))
    return sorted(found)


_CONV = {}  # per-conversion caches: a big scene must not rescan every image/folder for every node


def _conv_files():
    m = _CONV.get("files")
    if m is None:
        m = {}
        for im in bpy.data.images:
            if im.source == 'FILE' and im.filepath:
                m.setdefault(os.path.normcase(bpy.path.abspath(im.filepath)), im)
        _CONV["files"] = m
    return m


def _image_for_path(stored, notes):
    """Blender image for a stored texture path. A <UDIM> path becomes a UDIM tiled image."""
    import re
    stored = re.sub(r"<udim>", "<UDIM>", stored, flags=re.I)
    abs_path = bpy.path.abspath(stored)
    if not os.path.isabs(abs_path) and bpy.data.filepath:  # 'textures/x.png' next to the .blend
        abs_path = os.path.normpath(os.path.join(os.path.dirname(bpy.data.filepath), abs_path))
    name = basename_any(stored).replace("<UDIM>", "udim")
    if "<UDIM>" not in stored:
        key = os.path.normcase(abs_path)
        files = _conv_files()
        if key in files:
            return files[key]
        try:
            img = bpy.data.images.load(abs_path, check_existing=True)
        except RuntimeError:
            img = bpy.data.images.new(name, 8, 8)
            img.source = 'FILE'
            img.filepath = stored
            notes.append("file not found, image kept with its path so it can be relinked")
        files[key] = img
        return img
    # UDIM
    udim_done = _CONV.setdefault("udim", {})
    if stored in udim_done:
        return udim_done[stored]
    for im in bpy.data.images:
        if im.source == 'TILED' and im.filepath == stored:
            udim_done[stored] = im
            return im
    tiles = _udim_tiles(abs_path)
    img = None
    if tiles:
        try:
            img = bpy.data.images.load(abs_path.replace("<UDIM>", str(tiles[0])), check_existing=False)
        except RuntimeError:
            img = None
    if img is None:
        img = bpy.data.images.new(name, 8, 8)
        notes.append("no UDIM tiles found on disk, image kept with its <UDIM> path")
    img.source = 'TILED'
    img.filepath = stored
    have = {t.number for t in img.tiles}
    for n in tiles:
        if n not in have:
            try:
                img.tiles.new(tile_number=n)
            except TypeError:
                img.tiles.new(n)
    try:
        img.reload()
    except Exception:
        pass
    notes.append("UDIM tiles: " + (", ".join(str(t) for t in tiles) if tiles else "none found"))
    udim_done[stored] = img
    return img


def _convert_image_node(tree, node, log):
    """Replace one ND image node with a Blender Image Texture node; returns a short result text."""
    import json
    from .image_paths import iter_image_file_sockets, string_entries
    nd = node.get("mtlx_node_def") or ""
    vals = {ident: getattr(s, "default_value", "") for s, ident, _l in string_entries(node)}
    socks = list(iter_image_file_sockets(node, _image_lib()))
    path = ((getattr(socks[0][0], "default_value", "") if socks else "") or "").strip()
    lay = json.loads(node.get("mtlx_layout") or "{}")
    inmap, outmap = lay.get("in") or {}, lay.get("out") or {}
    notes = []

    tex = tree.nodes.new("ShaderNodeTexImage")
    tex.parent = node.parent
    tex.location = node.location
    tex.label = node.label or node.name
    if path:
        tex.image = _image_for_path(path, notes)
        if tex.image is not None and nd.rsplit("_", 1)[-1] in _NON_COLOR_TYPES:
            try:
                tex.image.colorspace_settings.name = "Non-Color"
            except Exception:
                pass
    else:
        notes.append("empty path, no image set")

    u, v = vals.get("uaddressmode", "periodic"), vals.get("vaddressmode", "periodic")
    if u != v:
        notes.append(f"U mode '{u}' and V mode '{v}' differ; Blender has one setting, using '{u}'")
    try:
        tex.extension = _EXTENSION_OF_ADDRESS.get(u, "REPEAT")
    except TypeError:
        tex.extension = "REPEAT"
        notes.append(f"address mode '{u}' not available, using periodic")
    if u == "constant":
        notes.append("constant becomes Clip (transparent outside 0..1, the ND node used its default colour)")
    tex.interpolation = _INTERP_OF_FILTER.get(vals.get("filtertype", "linear"), "Linear")
    fo_ids = inmap.get("frameoffset") or []
    fo = next((s for s in node.inputs if fo_ids and s.identifier == fo_ids[0]), None)
    if vals.get("framerange") or (fo is not None and getattr(fo, "default_value", 0)):
        notes.append("frame range/offset not converted (image sequence settings)")

    tc_ids = inmap.get("texcoord") or []
    tc = next((s for s in node.inputs if tc_ids and s.identifier == tc_ids[0]), None)
    if tc is not None and tc.is_linked:
        tree.links.new(tc.links[0].from_socket, tex.inputs["Vector"])
    for k, ident in enumerate((outmap.get("out") or [])[:2]):
        osock = next((s for s in node.outputs if s.identifier == ident), None)
        if osock is None:
            continue
        src = tex.outputs["Color"] if k == 0 else tex.outputs["Alpha"]
        for link in list(osock.links):
            tree.links.new(src, link.to_socket)

    old_name = node.name
    tree.nodes.remove(node)
    text = f"{old_name} -> Image Texture '{tex.label}'" + (" (" + "; ".join(notes) + ")" if notes else "")
    log.append("  " + text)
    return text


def _all_shader_trees():
    """(label, tree) for every material in the file and the user node groups inside them.

    Material node trees are all named 'Shader Nodetree', so trees are told apart by pointer, never by name.
    Library-linked data is skipped: it cannot be edited."""
    out, seen, skipped = [], set(), []

    def add(label, tree, owner):
        if tree is None or tree.as_pointer() in seen or tree.get("mtlx_osl_internal"):
            return
        seen.add(tree.as_pointer())
        if getattr(owner, "library", None) is not None or getattr(tree, "library", None) is not None:
            skipped.append(label)
            return
        out.append((label, tree))
        for n in tree.nodes:
            if n.bl_idname == "ShaderNodeGroup" and n.node_tree is not None:
                add("group " + n.node_tree.name, n.node_tree, n.node_tree)

    for mat in bpy.data.materials:
        if mat.use_nodes and mat.node_tree is not None:
            add(mat.name, mat.node_tree, mat)
    return out, skipped


class NODE_OT_mtlx_image_to_blender(bpy.types.Operator):
    """Replace ND image nodes with Blender Image Texture nodes; <UDIM> paths become UDIM tiled images"""
    bl_idname = "node.mtlx_image_to_blender"
    bl_label = "Convert to Blender Image Texture"
    bl_options = {"REGISTER", "UNDO"}

    scope: bpy.props.EnumProperty(
        name="Scope", options={'SKIP_SAVE'}, default='ACTIVE',
        items=[('ACTIVE', "Active Material", "Selected ND image nodes of the active material, or all of them if none is selected"),
               ('ALL', "All Materials", "Every ND image node in every material of this file")])

    def execute(self, context):
        skipped = []
        if self.scope == 'ALL':
            trees, skipped = _all_shader_trees()
            jobs = [(label, t, [n for n in t.nodes if _is_nd_image(n)]) for label, t in trees]
        else:
            ob = context.object
            mat = ob.active_material if ob else None
            if not (mat and mat.use_nodes and mat.node_tree):
                self.report({"ERROR"}, "No active material with nodes")
                return {"CANCELLED"}
            nds = [n for n in mat.node_tree.nodes if _is_nd_image(n)]
            jobs = [(mat.name, mat.node_tree, [n for n in nds if n.select] or nds)]
        jobs = [j for j in jobs if j[2]]
        if not jobs:
            self.report({"INFO"}, "No ND image nodes found")
            return {"CANCELLED"}
        _CONV.clear()
        log = [f"\n--- {datetime.now():%H:%M:%S} | convert ND image nodes to Image Texture ({self.scope}) ---"]
        done = total = 0
        for label, tree, nodes in jobs:
            log.append(f" {label}:")
            for node in nodes:
                total += 1
                try:
                    _convert_image_node(tree, node, log)
                    done += 1
                except Exception as e:
                    log.append(f"  failed on {node.name}: {e}")
        _CONV.clear()
        if skipped:
            log.append(" skipped (linked from a library, not editable): " + ", ".join(skipped))
        _mark_tags_dirty()
        _refresh_image_cache()
        msg = f"Converted {done} of {total} ND image node(s) in {len(jobs)} material/group(s)"
        if skipped:
            msg += f"; {len(skipped)} linked skipped"
        log.append(msg)
        write_log(log, sync_blend=False)
        self.report({"INFO"} if done else {"ERROR"}, msg)
        return {"FINISHED"} if done else {"CANCELLED"}


def _make_tex_menu(index):
    """One menu per texture slot: the texture's name, its node and input, then its actions."""
    idname = "MTLX_MT_tex_%d" % index

    def draw(self, context):
        layout = self.layout
        layout.operator_context = "INVOKE_DEFAULT"
        if index >= len(_IMG_CACHE):
            layout.label(text="Texture list changed - press Check Missing")
            return
        e = _IMG_CACHE[index]
        layout.label(text=basename_any(e["path"]) or "<empty path>", icon='TEXTURE')
        layout.label(text="Node: %s   Input: %s" % (e["node"], e["socket"]))
        layout.label(text=_owner_label_text(e))
        layout.separator()
        op = layout.operator("node.mtlx_image_select_node", text="Select Node", icon='RESTRICT_SELECT_OFF')
        _fill_owner(op, e)
        op = layout.operator("node.mtlx_image_find_folder", text="Find in Folder...", icon='FILE_FOLDER')
        _fill_owner(op, e)
        op = layout.operator("node.mtlx_image_relink_file", text="Relink From File...", icon='FILEBROWSER')
        _fill_owner(op, e)
        if not e["path"] and _PICK["files"]:
            layout.separator()
            layout.label(text="Files in %s" % os.path.basename(_PICK["folder"]) or _PICK["folder"], icon='FILE_FOLDER')
            for f in _PICK["files"][:30]:
                op = layout.operator("node.mtlx_image_use_file", text=os.path.relpath(f, _PICK["folder"]),
                                     icon='TEXTURE')
                _fill_owner(op, e)
                op.filepath = f

    return type(idname, (bpy.types.Menu,), {
        "bl_idname": idname, "bl_label": "Missing Texture", "draw": draw, "__module__": __name__})


TEX_MENU_CLASSES = [_make_tex_menu(i) for i in range(MAX_TEX_MENUS)]


def draw_nd_images(layout, context):
    """N panel block (3D View > USD Bake): ND image nodes, missing textures and their menus."""
    box = layout.box()
    box.label(text="ND Image Textures", icon='TEXTURE')
    row = box.row(align=True)
    row.operator("node.mtlx_osl_check_image_files", text="Check Missing", icon='VIEWZOOM')
    op = row.operator("node.mtlx_image_find_folder", text="Find All in Folder...", icon='FILE_FOLDER')
    _fill_owner(op, None)
    box.label(text="Convert to Blender Image Texture:")
    row = box.row(align=True)
    op = row.operator("node.mtlx_image_to_blender", text="Active Material", icon='IMAGE_DATA')
    op.scope = 'ACTIVE'
    op = row.operator("node.mtlx_image_to_blender", text="All Materials", icon='MATERIAL')
    op.scope = 'ALL'

    if not _IMG_STATE["checked"]:
        box.label(text="Press Check Missing to list textures")
        return
    if not _IMG_CACHE:
        box.label(text="All ND image textures are found", icon='CHECKMARK')
        return
    box.label(text="Missing: %d" % len(_IMG_CACHE), icon='ERROR')
    for i, e in enumerate(_IMG_CACHE[:MAX_TEX_MENUS]):
        r = box.row(align=True)
        name = basename_any(e["path"]) or "<empty path>"
        r.label(text=name, icon='TEXTURE')
        r.label(text="%s · %s" % (e["node"], e["socket"]))
        r.menu("MTLX_MT_tex_%d" % i, text="", icon='DOWNARROW_HLT')
    if len(_IMG_CACHE) > MAX_TEX_MENUS:
        box.label(text="... and %d more" % (len(_IMG_CACHE) - MAX_TEX_MENUS), icon='INFO')
