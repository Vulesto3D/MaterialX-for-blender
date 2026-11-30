"""Helpers for MaterialX image/texture file paths in OSL nodes."""
import glob
import os
import re
import bpy

from .nodes import _inner_script

# Tokens commonly used for UDIM/tile variants in USD/MaterialX/DCC pipelines.
_UDIM_TOKENS = ("<UDIM>", "<udim>", "<Udim>")
_UVTILE_TOKENS = ("<UVTILE>", "<uvtile>", "<UVTile>")
# Generic tile/sequence placeholders sometimes seen in paths.
_PATH_TOKENS = set(_UDIM_TOKENS + _UVTILE_TOKENS + ("<UDIMTILE>", "<udimtile>"))

_IMAGE_NODE_CATS = {
    "image", "tiledimage", "triplanarprojection", "latlongimage", "hextiledimage",
}


def basename_any(path):
    """File name of a path, also for Blender's '//relative.png' form.

    os.path.basename('//test.png') returns '' on Windows (ntpath reads '//' as a network
    path prefix), so split on slashes by hand."""
    return (path or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def dirname_any(path):
    """Folder part of a path, also for '//sub/relative.png' ('//' or '//sub')."""
    p = (path or "").replace("\\", "/")
    if "/" not in p:
        return ""
    head = p.rsplit("/", 1)[0]
    return "//" if head == "/" and p.startswith("//") else head


def _blend_dir():
    fp = bpy.data.filepath
    return os.path.dirname(fp) if fp else ""


def abspath(path, blend_data=None):
    if not path:
        return ""
    p = path
    # Handle plain relative paths (not //) against the .blend directory when possible.
    if not p.startswith("//") and not os.path.isabs(p):
        bdir = _blend_dir()
        if bdir:
            p = os.path.join(bdir, p)
    try:
        return bpy.path.abspath(p, library=blend_data)
    except Exception:
        try:
            return bpy.path.abspath(p)
        except Exception:
            return p


def to_blend_relative(path):
    """Return a //-relative path when the file is in/next to the saved .blend, else absolute."""
    if not path:
        return path
    abs_path = os.path.normpath(abspath(path))
    bdir = _blend_dir()
    if not bdir:
        return abs_path
    bdir_n = os.path.normpath(bdir)
    try:
        # Same drive/root on Windows too.
        if os.path.commonpath([abs_path, bdir_n]) != bdir_n:
            return abs_path
        rel = os.path.relpath(abs_path, bdir_n)
    except Exception:
        return abs_path
    if rel.startswith(".."):
        return abs_path
    return "//" + rel.replace("\\", "/")


def has_path_token(path):
    if not path:
        return False
    for tok in _PATH_TOKENS:
        if tok in path:
            return True
    # frame/sequence placeholders occasionally used with image sequences
    if re.search(r"<f+>|<F+>|<frame>|#+", path):
        return True
    return False


def _glob_patterns_for_path(abs_path):
    pats = [abs_path]
    variants = [abs_path]
    repls = []
    for tok in _UDIM_TOKENS:
        if tok in abs_path:
            repls.append((tok, "[0-9][0-9][0-9][0-9]"))
    for tok in _UVTILE_TOKENS:
        if tok in abs_path:
            repls.append((tok, "u*_v*"))
    for tok in ("<UDIMTILE>", "<udimtile>"):
        if tok in abs_path:
            repls.append((tok, "*"))
    # simple frame tokens -> wildcard
    if "<f>" in abs_path or "<F>" in abs_path or "<frame>" in abs_path:
        repls.append(("<f>", "*"))
        repls.append(("<F>", "*"))
        repls.append(("<frame>", "*"))
    if "#" in abs_path:
        # replace runs of # with wildcard
        variants.append(re.sub(r"#+", "*", abs_path))
    for src, dst in repls:
        variants.append(abs_path.replace(src, dst))
    # de-dup preserving order
    out, seen = [], set()
    for v in variants:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def path_exists(path, blend_data=None):
    """Return (exists, is_pattern). For patterned paths (e.g. <UDIM>), exists means any tile found."""
    if not path:
        return False, False
    abs_path = abspath(path, blend_data)
    patterned = has_path_token(path)
    patterns = _glob_patterns_for_path(abs_path) if patterned else [abs_path]
    for pat in patterns:
        try:
            if any(ch in pat for ch in "*?[]"):
                if glob.glob(pat):
                    return True, True
            else:
                if os.path.exists(pat):
                    return True, patterned
        except Exception:
            continue
    return False, patterned


def iter_osl_shader_trees():
    for mat in bpy.data.materials:
        if mat.use_nodes and mat.node_tree is not None:
            yield mat, mat.node_tree
    for ng in bpy.data.node_groups:
        if not ng.get("mtlx_osl_internal"):
            yield None, ng


def _is_image_nodedef(nd_name, lib=None):
    if not nd_name:
        return False
    if "image" in nd_name.lower():
        return True
    if lib is not None and nd_name in getattr(lib, "nd", {}):
        cat = (lib.nd[nd_name].get("node") or "").lower()
        if cat in _IMAGE_NODE_CATS:
            return True
    return False


def _filename_input_names(nd_name, lib):
    """MaterialX input names of type 'filename' on this NodeDef."""
    names = set()
    if lib is not None and nd_name in getattr(lib, "nd", {}):
        try:
            from .mtlxlib import nd_inputs
            for inp in nd_inputs(lib, lib.nd[nd_name]):
                if inp.get("type") == "filename":
                    names.add(inp.get("name") or "")
        except Exception:
            pass
    return names or {"file"}


def string_entries(node):
    """[(script_socket, ident, label)] exactly as the node draws its string fields:
    the entries of 'mtlx_string_inputs', each looked up in the node's inner OSL script."""
    import json
    script = _inner_script(node)
    if script is None:
        return []
    try:
        raw = json.loads(node.get("mtlx_string_inputs") or "[]")
    except (TypeError, ValueError):
        raw = []
    out = []
    for entry in raw:
        ident, label = (entry.get("ident", ""), entry.get("label", "")) if isinstance(entry, dict) else (str(entry), str(entry))
        if not ident:
            continue
        sock = next((x for x in script.inputs if x.identifier == ident or x.name == ident), None)
        if sock is not None and hasattr(sock, "default_value"):
            out.append((sock, ident, label or ident))
    return out


def iter_image_file_sockets(node, lib=None):
    """Yield (script_socket, mtlx_input_name, label) for the filename input(s) of an ND image node.

    Reads the same sockets the node shows in its Filename field (see string_entries); the
    layout map only tells which of them is the NodeDef's filename input."""
    import json
    nd_name = node.get("mtlx_node_def")
    if not nd_name:
        return
    wanted = _filename_input_names(nd_name, lib)
    try:
        inmap = json.loads(node.get("mtlx_layout") or "{}").get("in", {})
    except (TypeError, ValueError):
        inmap = {}
    ident_to_mtlx = {ident: name for name, idents in inmap.items() for ident in idents}
    entries = string_entries(node)
    # First choice: the field whose socket identifier IS the NodeDef's filename input ('file').
    exact = [(sock, ident, label) for sock, ident, label in entries if ident in wanted]
    if exact:
        for sock, ident, label in exact:
            yield sock, ident, label
        return
    yielded = False
    for sock, ident, label in entries:
        mname = ident_to_mtlx.get(ident, "")
        low = (label + " " + ident).lower()
        if mname in wanted or (not mname and ("file" in low)):
            yielded = True
            yield sock, (mname or "file"), label
    if yielded:
        return
    # Nothing matched by name: take the one string entry that looks like a file path.
    for sock, ident, label in entries:
        val = getattr(sock, "default_value", "")
        if isinstance(val, str) and re.search(r"\.(png|jpe?g|tiff?|exr|hdr|tga|bmp|tx|webp)\b|//|[\\/]", val, re.I):
            yield sock, ident_to_mtlx.get(ident, "file"), label
            return


def collect_image_nodes(lib=None, only_nd_image=False):
    """Return list of (material_or_none, tree, node, socket, mtlx_name, label)."""
    result = []
    for mat, tree in iter_osl_shader_trees():
        for node in getattr(tree, "nodes", ()):
            if node.bl_idname not in ("MTLX_OSL_Node", "ShaderNodeScript"):
                continue
            nd_name = node.get("mtlx_node_def")
            if not nd_name:
                continue
            if only_nd_image and not _is_image_nodedef(nd_name, lib):
                continue
            for sock, mname, label in iter_image_file_sockets(node, lib):
                # if not only_nd_image we still only care about filename-like inputs
                result.append((mat, tree, node, sock, mname, label))
    return result


def find_missing_image_files(lib=None, only_nd_image=True):
    missing = []
    for mat, tree, node, sock, mname, label in collect_image_nodes(lib=lib, only_nd_image=only_nd_image):
        path = getattr(sock, "default_value", "") or ""
        if not isinstance(path, str):
            continue
        path = path.strip()
        if not path:
            # empty file path: consider "missing" for image nodes? user asked for missing files;
            # treat empty as unset/missing for ND image nodes.
            missing.append({
                "material": mat, "tree": tree, "node": node, "socket": sock,
                "input": mname, "label": label, "path": path, "pattern": False,
            })
            continue
        exists, patterned = path_exists(path)
        if not exists:
            missing.append({
                "material": mat, "tree": tree, "node": node, "socket": sock,
                "input": mname, "label": label, "path": path, "pattern": patterned,
            })
    return missing


def _replace_basename_preserving_pattern(old_path, new_path):
    """If old_path had a UDIM/token pattern and new_path is a concrete file,
    try to keep the pattern style by substituting the tile/frame token back if detectable."""
    # If new selection is a concrete file matching UDIM number, convert to <UDIM> pattern.
    base = os.path.basename(new_path)
    dirn = os.path.dirname(new_path)
    # detect 4-digit UDIM tile 1001-9999
    m = re.search(r"(?<!\d)(1[0-9]{3}|[2-9][0-9]{3})(?!\d)", base)
    if m and any(tok in old_path for tok in _UDIM_TOKENS):
        new_base = base[:m.start()] + "<UDIM>" + base[m.end():]
        return os.path.join(dirn, new_base) if dirn else new_base
    if m and not has_path_token(old_path):
        # upgrading to UDIM pattern if user picked a tile? only when old looked like a bare tile name maybe not necessary.
        pass
    return new_path


def find_file_in_folder(folder, filename, old_path="", recursive=True):
    """Search for filename (or pattern-compatible match) under folder; subfolders only when recursive.
    Returns absolute path or ''."""
    if not folder:
        return ""
    folder = os.path.normpath(folder)
    if not os.path.isdir(folder):
        return ""
    name = basename_any(filename)
    if not name:
        return ""

    def _norm(s):
        return (s or "").strip().lower()

    target = _norm(name)
    # direct match
    candidate = os.path.join(folder, name)
    if os.path.exists(candidate):
        return candidate
    # case-insensitive direct match in top folder
    try:
        for f in os.listdir(folder):
            if _norm(f) == target:
                p = os.path.join(folder, f)
                if os.path.isfile(p):
                    return p
    except Exception:
        pass

    # if old_path/name had UDIM token, try to find any tile matching the stem
    udim_like = any(tok in (old_path or "") for tok in _UDIM_TOKENS) or any(tok in name for tok in _UDIM_TOKENS)
    if udim_like:
        glob_name = name
        for tok in _UDIM_TOKENS:
            glob_name = glob_name.replace(tok, "[0-9][0-9][0-9][0-9]")
        matches = glob.glob(os.path.join(folder, glob_name))
        if matches:
            return sorted(matches)[0]
        matches = glob.glob(os.path.join(folder, "**", glob_name), recursive=True)
        if matches:
            return sorted(matches)[0]

    if not recursive:
        return ""
    # recursive search by basename (case-insensitive)
    for root, _dirs, files in os.walk(folder):
        for f in files:
            if _norm(f) == target:
                return os.path.join(root, f)
        if udim_like:
            glob_name = name
            for tok in _UDIM_TOKENS:
                glob_name = glob_name.replace(tok, "[0-9][0-9][0-9][0-9]")
            matches = glob.glob(os.path.join(root, glob_name))
            if matches:
                return sorted(matches)[0]

    # Fallback: match by stem if extension differs? no - too risky for different images.
    return ""
