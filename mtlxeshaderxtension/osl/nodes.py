"""osl/nodes"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from .families import _osl_trees, get_lib, resolve_nodedef
from .make import make_osl
from .mtlxlib import LOG_NAME, OUT, write_log
from .params import SOCK, _SSS_LABEL, _sss_name
from .prelude import safe_check_osl
from .slots import MAX_ENUM, _slots, _store_slots


class _QuietOp:
    def report(self, kinds, message):
        pass


def _inner_script(node):
    """Return the internal ShaderNodeScript inside an MTLX_OSL_Node, or the node itself if it is a bare ShaderNodeScript."""
    if node is None:
        return None
    if getattr(node, "bl_idname", "") == "ShaderNodeScript":
        return node
    nt = getattr(node, "node_tree", None)
    if nt is None:
        return None
    return next((n for n in nt.nodes if n.bl_idname == "ShaderNodeScript"), None)


def _copy_default_value(val):
    if isinstance(val, str):
        return val
    try:
        return tuple(float(x) for x in val)
    except (TypeError, ValueError):
        return val


def _coerce_value(val, template, osl_type):
    """Convert preserved value to match the target socket's expected type if possible."""
    if val is None:
        return None
    if osl_type == "float":
        if isinstance(val, (tuple, list)):
            return float(val[0]) if val else 0.0
        return float(val)
    if osl_type == "int":
        if isinstance(val, (tuple, list)):
            return int(round(float(val[0]))) if val else 0
        return int(round(float(val)))
    if osl_type == "color":
        if isinstance(val, (int, float)):
            v = float(val)
            return (v, v, v, 1.0)
        seq = [float(x) for x in val]
        if len(seq) == 3:
            seq.append(1.0)
        return tuple((seq + [0.0, 0.0, 0.0, 1.0])[:4])
    if osl_type == "vector":
        if isinstance(val, (int, float)):
            v = float(val)
            return (v, v, v)
        seq = [float(x) for x in val][:3]
        return tuple((seq + [0.0, 0.0, 0.0])[:3])
    if osl_type == "string":
        return str(val) if not isinstance(val, (tuple, list)) else str(template or "")
    return val


def _clamp_for_range(val, vrange, osl_type):
    if vrange is None or val is None:
        return val
    lo, hi = vrange
    if osl_type == "float":
        v = float(val)
        if lo is not None and v < lo:
            v = float(lo)
        if hi is not None and v > hi:
            v = float(hi)
        return v
    if osl_type == "int":
        v = int(round(float(val)))
        if lo is not None and v < lo:
            v = int(math.floor(lo))
        if hi is not None and v > hi:
            v = int(math.ceil(hi))
        return v
    return val


def _ident_to_mtlx_map(node, direction="in"):
    """Return {socket_identifier: (mtlx_name, index)} from node's stored mtlx_layout."""
    mapping = {}
    raw = node.get("mtlx_layout")
    if not raw:
        return mapping
    try:
        section = json.loads(raw).get(direction, {})
    except (TypeError, ValueError):
        return mapping
    for mtlx_name, idents in section.items():
        for idx, ident in enumerate(idents):
            mapping[ident] = (mtlx_name, idx)
    return mapping


def _snapshot_inputs(node):
    by_ident, by_name, by_mtlx, by_script = {}, {}, {}, {}
    ident_map = _ident_to_mtlx_map(node, "in")
    for sock in getattr(node, "inputs", ()):
        if hasattr(sock, "default_value"):
            val = _copy_default_value(sock.default_value)
            by_ident[sock.identifier] = val
            by_name[sock.name] = val
            if sock.identifier in ident_map:
                by_mtlx[ident_map[sock.identifier]] = val
    script = _inner_script(node)
    if script is not None and script is not node:
        for sock in getattr(script, "inputs", ()):
            if hasattr(sock, "default_value"):
                val = _copy_default_value(sock.default_value)
                by_script[sock.identifier] = val
                by_ident.setdefault(sock.identifier, val)
                by_name.setdefault(sock.name, val)
                if sock.identifier in ident_map:
                    by_mtlx.setdefault(ident_map[sock.identifier], val)
    return by_ident, by_name, by_mtlx, by_script


def _snapshot_links(node):
    """Capture external incoming and outgoing links before rebuilding a CustomGroup interface."""
    in_map = _ident_to_mtlx_map(node, "in")
    out_map = _ident_to_mtlx_map(node, "out")
    in_links, out_links = [], []
    for sock in getattr(node, "inputs", ()):
        for link in getattr(sock, "links", ()):
            in_links.append((
                in_map.get(sock.identifier),
                sock.identifier,
                sock.name,
                link.from_socket,
            ))
    for sock in getattr(node, "outputs", ()):
        for link in getattr(sock, "links", ()):
            out_links.append((
                out_map.get(sock.identifier),
                sock.identifier,
                sock.name,
                link.to_socket,
            ))
    return in_links, out_links


def _restore_links(node, saved_links, inmap, outmap):
    if saved_links is None:
        return
    tree = getattr(node, "id_data", None)
    if tree is None:
        return
    in_links, out_links = saved_links

    def _find(sockets, mtlx_key, old_ident, old_name, layout_map):
        if mtlx_key is not None:
            mname, idx = mtlx_key
            idents = layout_map.get(mname) or []
            if idx < len(idents):
                hit = next((s for s in sockets if s.identifier == idents[idx]), None)
                if hit is not None:
                    return hit
        hit = next((s for s in sockets if s.identifier == old_ident), None)
        if hit is not None:
            return hit
        hit = next((s for s in sockets if s.name == old_name), None)
        if hit is not None:
            return hit
        return sockets[0] if len(sockets) == 1 else None

    for mtlx_key, old_ident, old_name, from_sock in in_links:
        dst = _find(node.inputs, mtlx_key, old_ident, old_name, inmap)
        if dst is not None and from_sock is not None:
            try:
                tree.links.new(from_sock, dst)
            except Exception:
                pass
    for mtlx_key, old_ident, old_name, to_sock in out_links:
        src = _find(node.outputs, mtlx_key, old_ident, old_name, outmap)
        if src is not None and to_sock is not None:
            try:
                tree.links.new(src, to_sock)
            except Exception:
                pass


def _ensure_inner_tree(node):
    """Ensure MTLX_OSL_Node owns a private internal ShaderNodeTree with GroupInput/UVMap/Script/GroupOutput."""
    nt = getattr(node, "node_tree", None)
    if nt is None:
        nt = bpy.data.node_groups.new(".mtlx_osl_inner", "ShaderNodeTree")
        node.node_tree = nt
    nt["mtlx_osl_internal"] = True
    nt.use_fake_user = False
    grp_in = next((n for n in nt.nodes if n.bl_idname == "NodeGroupInput"), None)
    if grp_in is None:
        grp_in = nt.nodes.new("NodeGroupInput")
        grp_in.location = (-300, 0)
    uv_map = next((n for n in nt.nodes if n.bl_idname == "ShaderNodeUVMap"), None)
    if uv_map is None:
        uv_map = nt.nodes.new("ShaderNodeUVMap")
        uv_map.location = (-300, -300)
    script = next((n for n in nt.nodes if n.bl_idname == "ShaderNodeScript"), None)
    if script is None:
        script = nt.nodes.new("ShaderNodeScript")
        script.location = (0, 0)
    grp_out = next((n for n in nt.nodes if n.bl_idname == "NodeGroupOutput"), None)
    if grp_out is None:
        grp_out = nt.nodes.new("NodeGroupOutput")
        grp_out.location = (300, 0)
    return nt, grp_in, script, grp_out


def _udim_tile_files(path):
    """[(tile number, absolute file)] of a path containing <UDIM>, sorted; [] for any other path."""
    import re
    if not re.search("<udim>", path or "", re.I):
        return []
    p = bpy.path.abspath(path)
    if not os.path.isabs(p) and bpy.data.filepath:  # 'textures/x.<UDIM>.png' next to the .blend
        p = os.path.join(os.path.dirname(bpy.data.filepath), p)
    folder, pattern = os.path.split(os.path.normpath(p))
    if not os.path.isdir(folder):
        return []
    token = re.search("<udim>", pattern, re.I).group(0)
    rx = re.compile("^" + re.escape(pattern).replace(re.escape(token), r"(\d{4})") + "$", re.I)
    found = []
    for f in os.listdir(folder):
        m = rx.match(f)
        if m:
            found.append((int(m.group(1)), os.path.join(folder, f)))
    return sorted(found)


def _wire_internal_uv(nt, script_node):
    """Ensure an internal ShaderNodeUVMap is wired to _mtlx_uv so Cycles always exports mesh UVs."""
    if nt is None or script_node is None:
        return False
    s_uv = next((s for s in script_node.inputs if s.identifier == "_mtlx_uv" or s.name == "_mtlx_uv"), None)
    if s_uv is None:
        return False
    uv_map = next((n for n in nt.nodes if n.bl_idname == "ShaderNodeUVMap"), None)
    if uv_map is None:
        uv_map = nt.nodes.new("ShaderNodeUVMap")
        uv_map.location = (-300, -300)
    uv_out = next((s for s in uv_map.outputs if s.name == "UV"), None)
    if uv_out is None and len(uv_map.outputs):
        uv_out = uv_map.outputs[0]
    if uv_out is None:
        return False
    existing = [lnk for lnk in nt.links if lnk.to_socket == s_uv]
    if len(existing) == 1 and existing[0].from_socket == uv_out:
        return False
    for lnk in existing:
        nt.links.remove(lnk)
    nt.links.new(uv_out, s_uv)
    return True


def _socket_has_active_link(sock):
    if sock is None:
        return False
    links = getattr(sock, "links", None)
    if links is not None and len(links):
        return any(not getattr(lnk, "is_muted", False) for lnk in links)
    return bool(getattr(sock, "is_linked", False))


class MTLX_OSL_Node(bpy.types.ShaderNodeCustomGroup):
    """MaterialX OSL wrapper node with native Blender slider range limits."""
    bl_idname = "MTLX_OSL_Node"
    bl_label = "MaterialX OSL Node"

    def init(self, context):
        _ensure_inner_tree(self)

    def copy(self, node):
        nt = getattr(node, "node_tree", None)
        if nt is not None:
            dup = nt.copy()
            dup["mtlx_osl_internal"] = True
            dup.use_fake_user = False
            self.node_tree = dup
            self._sync_geom_links()

    def free(self):
        nt = getattr(self, "node_tree", None)
        self.node_tree = None
        if nt is not None and nt.get("mtlx_osl_internal") and getattr(nt, "users", 0) == 0:
            try:
                bpy.data.node_groups.remove(nt)
            except Exception:
                pass

    def _sync_geom_links(self):
        """Keep geom sockets wired and update _mtlx_geom_mask to reflect external link state."""
        nt = getattr(self, "node_tree", None)
        if nt is None:
            return
        grp_in = next((n for n in nt.nodes if n.bl_idname == "NodeGroupInput"), None)
        script = next((n for n in nt.nodes if n.bl_idname == "ShaderNodeScript"), None)
        if script is None:
            return
        changed = _wire_internal_uv(nt, script)
        raw = self.get("mtlx_geom_map")
        mask = 0
        if raw and grp_in is not None:
            try:
                gmap = json.loads(raw)
            except (TypeError, ValueError):
                gmap = {}
            for iface_ident, info in gmap.items():
                if isinstance(info, dict):
                    script_ident = info.get("script", "")
                    bit = int(info.get("bit", 0) or 0)
                else:
                    script_ident = str(info)
                    bit = 0
                outer = next((s for s in self.inputs if s.identifier == iface_ident), None)
                g_out = next((s for s in grp_in.outputs if s.identifier == iface_ident), None)
                s_in = next((s for s in script.inputs if s.identifier == script_ident or s.name == script_ident), None)
                if g_out is not None and s_in is not None:
                    existing = [lnk for lnk in nt.links if lnk.to_socket == s_in]
                    if len(existing) != 1 or existing[0].from_socket != g_out:
                        for lnk in existing:
                            nt.links.remove(lnk)
                        nt.links.new(g_out, s_in)
                        changed = True
                if bit and _socket_has_active_link(outer):
                    mask |= bit
        s_mask = next((s for s in script.inputs if s.identifier == "_mtlx_geom_mask" or s.name == "_mtlx_geom_mask"), None)
        if s_mask is not None and hasattr(s_mask, "default_value"):
            try:
                old_mask = int(round(s_mask.default_value))
            except (TypeError, ValueError):
                old_mask = None
            if old_mask != mask:
                try:
                    s_mask.default_value = mask
                    changed = True
                except Exception:
                    pass
        # <UDIM> files: list the tile files for the OSL (constants, see gen.py ND image). Rescans only when the
        # path changed (or the script was regenerated and lost the values).
        s_n = next((s for s in script.inputs if s.identifier == "_mtlx_udim_n" or s.name == "_mtlx_udim_n"), None)
        if s_n is not None and hasattr(s_n, "default_value"):
            try:
                changed = self._sync_udim_tiles(script, s_n) or changed
            except Exception:
                pass
        if changed:
            if hasattr(nt, "update_tag"):
                nt.update_tag()
            parent = getattr(self, "id_data", None)
            if parent is not None and hasattr(parent, "update_tag"):
                parent.update_tag()

    def _sync_udim_tiles(self, script, s_n):
        """Fill _mtlx_udim_n / _t<k> / _f<k> from the node's file path. True when a value changed."""
        from .gen import UDIM_MAX
        idents = (json.loads(self.get("mtlx_layout") or "{}").get("in") or {}).get("file") or []
        fsock = next((s for s in script.inputs if idents and s.identifier == idents[0]), None)
        path = str(getattr(fsock, "default_value", "") or "")
        have = int(s_n.default_value)
        if self.get("mtlx_udim_key") == path and self.get("mtlx_udim_n", -1) == have:
            return False
        tiles = _udim_tile_files(path)[:UDIM_MAX]
        changed = have != len(tiles)
        s_n.default_value = len(tiles)
        for k in range(UDIM_MAX):
            ts = next((s for s in script.inputs if s.identifier == f"_mtlx_udim_t{k}"), None)
            fs = next((s for s in script.inputs if s.identifier == f"_mtlx_udim_f{k}"), None)
            num, fil = tiles[k] if k < len(tiles) else (-1, "")
            if ts is not None and int(ts.default_value) != num:
                ts.default_value, changed = num, True
            if fs is not None and fs.default_value != fil:
                fs.default_value, changed = fil, True
        self["mtlx_udim_key"] = path
        self["mtlx_udim_n"] = len(tiles)
        if changed:
            # Tagging the node tree alone does not make Cycles rebuild the OSL shader; tag the material(s).
            tree = getattr(self, "id_data", None)
            owners = [m for m in bpy.data.materials
                      if m.node_tree is not None and tree is not None
                      and m.node_tree.as_pointer() == tree.as_pointer()]
            for mat in owners or [m for m in bpy.data.materials if m.use_nodes]:
                mat.update_tag()
        return changed

    def update(self):
        self._sync_geom_links()

    def draw_label(self):
        return self.label or self.get("mtlx_node_def") or self.name

    def draw_buttons(self, context, layout):
        # String/filename inputs cannot be wired through NodeGroupInput in Cycles OSL;
        # expose enum string slots and plain string/filename sockets directly on the node.
        script = _inner_script(self)
        if script is None:
            return
        shown_idents = set()
        for i, sl in enumerate(_slots(self)[:MAX_ENUM]):
            if sl.get("is_string"):
                layout.prop(self, f"mtlx_e{i}", text=sl["label"])
                shown_idents.add(sl.get("sock", ""))
        raw = self.get("mtlx_string_inputs")
        if not raw:
            return
        try:
            entries = json.loads(raw)
        except (TypeError, ValueError):
            return
        for entry in entries:
            if isinstance(entry, dict):
                ident, label = entry.get("ident", ""), entry.get("label", "")
            else:
                ident, label = str(entry), str(entry)
            if not ident or ident in shown_idents:
                continue
            s_in = next((s for s in script.inputs if s.identifier == ident or s.name == ident), None)
            if s_in is not None and hasattr(s_in, "default_value"):
                layout.prop(s_in, "default_value", text=label or ident)


def _rewrite_osl_nodes(gpu, update_sockets=False, context=None):
    """Regenerate the OSL text (and optionally recompile sockets/layouts) of every MaterialX OSL node."""
    count = 0
    lib = get_lib()
    ctx = context or getattr(bpy, "context", None)
    log = []
    op = _QuietOp()
    for tree in _osl_trees():
        for node in list(tree.nodes):
            if node.bl_idname not in ("MTLX_OSL_Node", "ShaderNodeScript") or "mtlx_node_def" not in node:
                continue
            raw_nd = node.get("mtlx_node_def")
            nd_name = resolve_nodedef(lib, raw_nd)
            if not nd_name or nd_name not in lib.nd:
                continue
            if update_sockets and ctx is not None:
                _apply_script(ctx, node, nd_name, log, op, preserve_values=True)
            else:
                by_ident, by_name, _by_mtlx, by_script = _snapshot_inputs(node)
                src, rep, shader, P = make_osl(lib, nd_name, gpu)
                name = shader + ".osl"
                txt = bpy.data.texts.get(name) or bpy.data.texts.new(name)
                txt.clear()
                txt.write(src)
                script_node = _inner_script(node)
                if script_node is None:
                    continue
                script_node.script = txt
                node["mtlx_node_def"] = nd_name
                node["mtlx_subsurface"] = _sss_name(gpu)
                _script_update(script_node)
                if node.bl_idname == "MTLX_OSL_Node":
                    nt = getattr(node, "node_tree", None)
                    if nt is not None:
                        grp_in = next((n for n in nt.nodes if n.bl_idname == "NodeGroupInput"), None)
                        grp_out = next((n for n in nt.nodes if n.bl_idname == "NodeGroupOutput"), None)
                        layout_data = {}
                        try:
                            layout_data = json.loads(node.get("mtlx_layout", "{}"))
                        except (TypeError, ValueError):
                            layout_data = {}
                        inmap = layout_data.get("in", {})
                        outmap = layout_data.get("out", {})
                        new_gmap = {}
                        if grp_in is not None:
                            in_cursor = {}
                            for spec in P.specs:
                                if spec["is_output"]:
                                    continue
                                if spec["osl_type"] == "string":
                                    s_in = next((s for s in script_node.inputs if s.identifier == spec["ident"] or s.name == spec["ident"]), None)
                                    if s_in is not None and spec["ident"] in by_script:
                                        try:
                                            s_in.default_value = by_script[spec["ident"]]
                                        except Exception:
                                            pass
                                    continue
                                idx = in_cursor.get(spec["mtlx_name"], 0)
                                in_cursor[spec["mtlx_name"]] = idx + 1
                                idents = inmap.get(spec["mtlx_name"]) or []
                                cand = idents[idx] if idx < len(idents) else None
                                if cand is not None:
                                    if spec.get("geom"):
                                        new_gmap[cand] = {"script": spec["ident"], "bit": int(spec.get("geom_bit", 0))}
                                    g_out = next((s for s in grp_in.outputs if s.identifier == cand), None)
                                    s_in = next((s for s in script_node.inputs if s.identifier == spec["ident"] or s.name == spec["ident"]), None)
                                    if g_out is not None and s_in is not None and not any(
                                            lnk.from_socket == g_out and lnk.to_socket == s_in for lnk in nt.links):
                                        nt.links.new(g_out, s_in)
                        if new_gmap or "mtlx_geom_map" in node:
                            node["mtlx_geom_map"] = json.dumps(new_gmap)
                        if grp_out is not None:
                            out_cursor = {}
                            for spec in P.specs:
                                if not spec["is_output"]:
                                    continue
                                idx = out_cursor.get(spec["mtlx_name"], 0)
                                out_cursor[spec["mtlx_name"]] = idx + 1
                                idents = outmap.get(spec["mtlx_name"]) or []
                                cand = idents[idx] if idx < len(idents) else None
                                if cand is not None:
                                    g_in = next((s for s in grp_out.inputs if s.identifier == cand), None)
                                    s_out = next((s for s in script_node.outputs if s.identifier == spec["ident"] or s.name == spec["ident"]), None)
                                    if g_in is not None and s_out is not None and not any(
                                            lnk.from_socket == s_out and lnk.to_socket == g_in for lnk in nt.links):
                                        nt.links.new(s_out, g_in)
                        _wire_internal_uv(nt, script_node)
                        node._sync_geom_links()
                else:
                    for sock in script_node.inputs:
                        if hasattr(sock, "default_value"):
                            old = by_ident.get(sock.identifier)
                            if old is None:
                                old = by_name.get(sock.name)
                            if old is not None:
                                try:
                                    sock.default_value = old
                                except Exception:
                                    pass
                    node["mtlx_layout"] = json.dumps({"in": P.inmap, "out": P.outmap})
                _store_slots(node, nd_name)
            count += 1
    if log:
        write_log(log, sync_blend=False)
    return count


def _subsurface_changed(self, context):
    """Subsurface setting changed: rewrite all OSL nodes now (no need to add them again)."""
    try:
        gpu = gpu_safe_for(bpy.context)
        n = _rewrite_osl_nodes(gpu, context=context)
        write_log([f"subsurface -> {self.subsurface_mode}: rewrote {n} OSL nodes ({_SSS_LABEL[_sss_name(gpu)]})"],
                  sync_blend=False)
    except Exception:
        write_log([f"\n--- {datetime.now():%H:%M:%S} | SUBSURFACE CHANGE ERROR ---", traceback.format_exc()],
                  sync_blend=False)


def gpu_safe_for(context):
    """Subsurface method written into the OSL: 'none' (Off) or 'random_walk' (Full BSSRDF)."""
    scene = getattr(context, "scene", None) or bpy.context.scene
    props = getattr(scene, "mtlx_osl_props", None)
    mode = getattr(props, "subsurface_mode", "OFF")
    return "random_walk" if mode == "RANDOM_WALK" else "none"


def _find_node_editor_override(node):
    ctx = getattr(bpy, "context", None)
    wm = getattr(ctx, "window_manager", None) if ctx is not None else None
    if wm is None:
        return {}
    tree = getattr(node, "id_data", None)
    fallback = None
    for win in getattr(wm, "windows", ()):
        scr = getattr(win, "screen", None)
        if scr is None:
            continue
        for area in getattr(scr, "areas", ()):
            if area.type != "NODE_EDITOR":
                continue
            sd = getattr(area, "spaces", None)
            space = sd.active if sd is not None else None
            if space is None or getattr(space, "tree_type", "") != "ShaderNodeTree":
                continue
            reg = next((r for r in area.regions if r.type == "WINDOW"), None)
            info = {"window": win, "screen": scr, "area": area, "space_data": space, "node": node}
            if reg is not None:
                info["region"] = reg
            if tree is not None and getattr(space, "edit_tree", None) == tree:
                return info
            if fallback is None:
                fallback = info
    return fallback or {}


def _script_update(node):
    """Let Cycles read the OSL and build the sockets; works with or without a Shader Editor."""
    ctx = getattr(bpy, "context", None)
    if ctx is not None:
        tree = getattr(node, "id_data", None)
        override = _find_node_editor_override(node)
        if override and getattr(override.get("space_data"), "edit_tree", None) == tree:
            try:
                with ctx.temp_override(**override):
                    bpy.ops.node.shader_script_update()
                return
            except Exception:
                pass
        try:
            with ctx.temp_override(node=node):
                bpy.ops.node.shader_script_update()
            return
        except Exception:
            pass
        if override:
            try:
                with ctx.temp_override(**override):
                    bpy.ops.node.shader_script_update()
                return
            except Exception:
                pass
    try:
        bpy.ops.node.shader_script_update()
    except Exception:
        pass


def _build_custom_group_interface(context, node, P, script_node, compiled, preserve_values,
                                  saved_ident, saved_name, saved_mtlx, saved_script, saved_links, log):
    """Rebuild node.node_tree.interface from P.specs with native min/max/subtype bounds."""
    nt, grp_in, script_node, grp_out = _ensure_inner_tree(node)

    # Remove old internal links and interface sockets
    for lnk in list(nt.links):
        nt.links.remove(lnk)
    nt.interface.clear()

    inmap, outmap = {}, {}
    in_entries, out_pairs, string_inputs = [], [], []
    ranges = {}

    for spec in P.specs:
        is_out = spec["is_output"]
        osl_type = spec["osl_type"]
        script_ident = spec["ident"]
        mtlx_name = spec["mtlx_name"]
        ui_label = spec["ui_label"] or script_ident
        vrange = spec["range"]
        geom = spec["geom"]
        py_d = spec["default"]

        if is_out:
            sock_type = SOCK.get(osl_type, "NodeSocketFloat")
            item = nt.interface.new_socket(name=ui_label, in_out='OUTPUT', socket_type=sock_type)
            outmap.setdefault(mtlx_name, []).append(item.identifier)
            out_pairs.append((item.identifier, script_ident))
            continue

        if osl_type == "string":
            inmap.setdefault(mtlx_name, []).append(script_ident)
            string_inputs.append({"ident": script_ident, "label": ui_label})
            s_in = next((s for s in script_node.inputs if s.identifier == script_ident or s.name == script_ident), None)
            if s_in is not None and hasattr(s_in, "default_value"):
                val = saved_script.get(script_ident) if preserve_values else None
                if val is None and preserve_values:
                    val = saved_name.get(ui_label) or saved_ident.get(script_ident)
                if val is None:
                    val = py_d
                if val is not None:
                    try:
                        s_in.default_value = str(val)
                    except Exception as e:
                        log.append(f"  default {script_ident}: {e}")
            continue

        mtlx_idx = len(inmap.get(mtlx_name, []))
        sock_type = SOCK.get(osl_type, "NodeSocketFloat")
        item = nt.interface.new_socket(name=ui_label, in_out='INPUT', socket_type=sock_type)

        if vrange is not None:
            lo, hi = vrange
            if osl_type == "float":
                if lo is not None:
                    item.min_value = float(lo)
                if hi is not None:
                    item.max_value = float(hi)
                if lo == 0.0 and hi == 1.0:
                    try:
                        item.subtype = 'FACTOR'
                    except Exception:
                        pass
                ranges[item.identifier] = [lo, hi, False]
            elif osl_type == "int":
                if lo is not None:
                    item.min_value = int(math.floor(lo))
                if hi is not None:
                    item.max_value = int(math.ceil(hi))
                ranges[item.identifier] = [lo, hi, True]

        if geom:
            try:
                item.hide_value = True
            except Exception:
                pass

        chosen = None
        if preserve_values:
            raw_old = saved_mtlx.get((mtlx_name, mtlx_idx))
            if raw_old is None:
                raw_old = saved_ident.get(script_ident)
            if raw_old is None and ui_label:
                raw_old = saved_name.get(ui_label)
            if raw_old is None:
                raw_old = saved_name.get(script_ident)
            if raw_old is not None:
                try:
                    chosen = _clamp_for_range(_coerce_value(raw_old, py_d, osl_type), vrange, osl_type)
                except (TypeError, ValueError):
                    chosen = None
        if chosen is None and py_d is not None:
            chosen = _clamp_for_range(_coerce_value(py_d, py_d, osl_type), vrange, osl_type)
        if chosen is not None and hasattr(item, "default_value"):
            try:
                item.default_value = chosen
            except Exception as e:
                log.append(f"  iface default {script_ident}: {e}")

        inmap.setdefault(mtlx_name, []).append(item.identifier)
        in_entries.append((item.identifier, spec, chosen))

    if hasattr(nt, "interface_update"):
        try:
            nt.interface_update(context)
        except Exception:
            pass

    for iface_ident, script_ident in out_pairs:
        g_in = next((s for s in grp_out.inputs if s.identifier == iface_ident), None)
        s_out = next((s for s in script_node.outputs if s.identifier == script_ident or s.name == script_ident), None)
        if g_in is not None and s_out is not None:
            nt.links.new(s_out, g_in)

    geom_map = {}
    for iface_ident, spec, chosen in in_entries:
        script_ident = spec["ident"]
        s_in = next((s for s in script_node.inputs if s.identifier == script_ident or s.name == script_ident), None)
        g_out = next((s for s in grp_in.outputs if s.identifier == iface_ident), None)
        outer = next((s for s in node.inputs if s.identifier == iface_ident), None)

        if chosen is not None and outer is not None and hasattr(outer, "default_value"):
            try:
                outer.default_value = chosen
            except Exception as e:
                log.append(f"  socket default {script_ident}: {e}")

        if g_out is not None and s_in is not None:
            nt.links.new(g_out, s_in)
        if spec["geom"]:
            geom_map[iface_ident] = {"script": script_ident, "bit": int(spec.get("geom_bit", 0))}

    _wire_internal_uv(nt, script_node)
    node["mtlx_layout"] = json.dumps({"in": inmap, "out": outmap})
    node["mtlx_geom_map"] = json.dumps(geom_map)
    node["mtlx_string_inputs"] = json.dumps(string_inputs)
    node["mtlx_ranges"] = json.dumps(ranges)

    if preserve_values and saved_links is not None:
        _restore_links(node, saved_links, inmap, outmap)
    node._sync_geom_links()


def _apply_script(context, node, nd_name, log, op, preserve_values=False):
    """Generate OSL for one nodedef, compile into the node (MTLX_OSL_Node or a bare ShaderNodeScript)."""
    if preserve_values:
        saved_ident, saved_name, saved_mtlx, saved_script = _snapshot_inputs(node)
        saved_links = _snapshot_links(node) if node.bl_idname == "MTLX_OSL_Node" else None
    else:
        saved_ident, saved_name, saved_mtlx, saved_script, saved_links = {}, {}, {}, {}, None

    gpu_safe = gpu_safe_for(context)
    src, rep, shader, P = make_osl(get_lib(), nd_name, gpu_safe)
    name = shader + ".osl"
    for line, cnt in Counter(rep).items():
        log.append(f"  {cnt}x {line}" if cnt > 1 else f"  {line}")
    missing = sorted({r.strip() for r in rep if "!!" in r})

    txt = bpy.data.texts.get(name) or bpy.data.texts.new(name)
    txt.clear()
    txt.write(src)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "_last_compile.osl").write_text(src, encoding="utf-8")

    node["mtlx_node_def"] = nd_name
    node["mtlx_subsurface"] = _sss_name(gpu_safe)
    try:
        node.mtlx_variant = nd_name
    except (TypeError, ValueError):
        pass
    node.label = nd_name

    sc = context.scene
    if sc.render.engine == "CYCLES":
        sc.cycles.shading_system = True
    else:
        msg = "Set Render Engine to Cycles so the OSL script can compile"
        log.append("  WARNING: " + msg)
        op.report({"WARNING"}, msg)

    ok_safe, crash_info, probe_out = safe_check_osl(src)
    if not ok_safe:
        log.extend(crash_info)
        op.report({"ERROR"}, f"oslcomp crashed on {nd_name} (Blender kept safe); see {LOG_NAME}")
        return False

    is_custom = node.bl_idname == "MTLX_OSL_Node"
    if is_custom:
        nt, _grp_in, script_node, _grp_out = _ensure_inner_tree(node)
        script_node.mode = "INTERNAL"
        script_node.script = txt
        nt.nodes.active = script_node
        script_node.select = True
    else:
        script_node = node
        script_node.mode = "INTERNAL"
        script_node.script = txt
        node.id_data.nodes.active = node
        node.select = True

    try:
        _script_update(script_node)
    except Exception as e:
        log.append(f"  shader_script_update failed: {e}")

    compiled = bool(script_node.inputs or script_node.outputs)
    if not compiled:
        if probe_out:
            err_lines = [l for l in probe_out.splitlines() if "error:" in l.lower() or "warning:" in l.lower()]
            if err_lines:
                log.append("  OSL compiler output:\n" + "\n".join("    " + l for l in err_lines[:40]))
        for s in list(script_node.inputs):
            script_node.inputs.remove(s)
        for s in list(script_node.outputs):
            script_node.outputs.remove(s)
        for o, t, n, d, py_d, _, ui_lbl in P:
            try:
                sock = (script_node.outputs if o else script_node.inputs).new(SOCK[t], ui_lbl or n)
                if not is_custom and not o and hasattr(sock, "default_value"):
                    val = saved_ident.get(n) if preserve_values else None
                    if val is None and preserve_values and ui_lbl:
                        val = saved_name.get(ui_lbl)
                    if val is not None:
                        sock.default_value = val
                    elif py_d is not None:
                        sock.default_value = py_d
            except Exception as e:
                log.append(f"  ERROR socket {n}: {e}")
        msg = f"OSL did not compile (see {LOG_NAME}); sockets added by hand"
        log.append("  WARNING: " + msg)
        op.report({"WARNING"}, msg)

    if is_custom:
        _build_custom_group_interface(
            context, node, P, script_node, compiled, preserve_values,
            saved_ident, saved_name, saved_mtlx, saved_script, saved_links, log)
        tree = node.id_data
        tree.nodes.active = node
        node.select = True
    else:
        ranges = {}
        for spec in P.specs:
            if not spec["is_output"] and spec["range"] is not None and spec["osl_type"] in ("float", "int"):
                lo, hi = spec["range"]
                ranges[spec["ident"]] = [lo, hi, spec["osl_type"] == "int"]
        node["mtlx_ranges"] = json.dumps(ranges)
        if compiled:
            for o, t, n, d, py_d, _, ui_lbl in P:
                if o:
                    continue
                sock = next((s for s in node.inputs if s.identifier == n or s.name == n), None)
                if sock is None:
                    continue
                if ui_lbl and sock.name == n:
                    sock.name = ui_lbl
                if hasattr(sock, "default_value"):
                    try:
                        val = saved_ident.get(n) if preserve_values else None
                        if val is None and preserve_values:
                            val = saved_name.get(ui_lbl or sock.name) or saved_name.get(n)
                        if val is not None:
                            sock.default_value = val
                        elif py_d is not None:
                            sock.default_value = py_d
                    except Exception as e:
                        log.append(f"  default {n}: {e}")
        node["mtlx_layout"] = json.dumps({"in": P.inmap, "out": P.outmap})

    if missing:
        msg = f"{len(missing)} sub-nodes have no OSL implementation - see {LOG_NAME}"
        log.append("  WARNING: " + msg)
        op.report({"WARNING"}, msg)
    log.append(f"  nodedef={nd_name} inputs={[f'{s.name}:{s.type}' for s in node.inputs]}")
    log.append(f"  outputs={[f'{s.name}:{s.type}' for s in node.outputs]}")
    _store_slots(node, nd_name)
    return compiled


def gpu_safe_summary(context):
    return _SSS_LABEL[_sss_name(gpu_safe_for(context))]
