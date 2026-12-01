"""
export_usd.py - export the Blender scene to USD and its MaterialX graphs to
.mtlx files, with NO texture baking.

Output matches what Unreal Engine (and other MaterialX consumers) expect:

  * <MaterialX folder>/<Material>.mtlx is a FLAT document: shader nodes and
    the surface node sit at the document root (no nodegraph wrapper), nodes
    are connected with nodename= / output=, the surface node lists all of its
    inputs with explicit values, and a <surfacematerial> points at it -
    the same layout as a hand-authored Standard Surface file.
  * The USD keeps one Material prim per Blender material that REFERENCES that
    .mtlx (references = @./materials/Name.mtlx@</MaterialX/Materials/Name>).
    Optionally the network is embedded into the USD instead.
  * Lights, world (environment) lights and cameras can be left out.

Loaded by __main__.py: register(main_namespace) is called from its register().
"""
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import bpy

_M = None  # the add-on API module (api.py), bound in register()


def _main():
    if _M is None:
        raise RuntimeError("MaterialX export is not bound to the main add-on")
    return _M


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def safe_identifier(name):
    value = re.sub(r"[^A-Za-z0-9_]", "_", name or "")
    if not value or value[0].isdigit():
        value = "_" + value
    return value


def _forward(path):
    return path.replace("\\", "/")


def _mtlx_udim_path_value(path, mtlx_dir, relative, copy_dir):
    """Path for a <UDIM> texture set: every tile file is copied (when copying) and the token is kept."""
    folder, pattern = os.path.split(path)
    token = re.search("<udim>", pattern, re.I).group(0)
    if copy_dir is not None and os.path.isdir(folder):
        rx = re.compile("^" + re.escape(pattern).replace(re.escape(token), r"(\d{4})") + "$", re.I)
        tiles = [(m.group(1), f) for f in os.listdir(folder) for m in [rx.match(f)] if m]
        if tiles:
            os.makedirs(copy_dir, exist_ok=True)
            stem_pattern, index = pattern, 0
            while True:  # same name unless a different file of that name is already there
                targets = [(f, os.path.join(copy_dir, stem_pattern.replace(token, n))) for n, f in tiles]
                if all(not os.path.exists(t) or os.path.getsize(t) == os.path.getsize(os.path.join(folder, f))
                       for f, t in targets):
                    break
                index += 1
                head, tail = pattern.split(token, 1)
                base, sep = re.match(r"^(.*?)([._-]*)$", head).groups()
                stem_pattern = "%s_%d%s%s%s" % (base, index, sep, token, tail)
            for f, t in targets:
                if not os.path.exists(t):
                    shutil.copyfile(os.path.join(folder, f), t)
            path = os.path.join(copy_dir, stem_pattern)
    path = re.sub("<udim>", "<UDIM>", path, flags=re.I)
    if relative:
        try:
            return _forward(os.path.relpath(path, mtlx_dir))
        except ValueError:  # different drive
            pass
    return _forward(path)


def _mtlx_path_value(path, mtlx_dir, relative, copy_dir):
    """Path stored in the .mtlx for an image file."""
    if not path:
        return path
    path = os.path.abspath(bpy.path.abspath(path))
    if re.search("<udim>", path, re.I):
        return _mtlx_udim_path_value(path, mtlx_dir, relative, copy_dir)
    if copy_dir is not None and os.path.isfile(path):
        os.makedirs(copy_dir, exist_ok=True)
        target = os.path.join(copy_dir, os.path.basename(path))
        if (os.path.exists(target)
                and os.path.getsize(target) != os.path.getsize(path)):
            stem, ext = os.path.splitext(os.path.basename(path))
            index = 1
            while os.path.exists(target):
                target = os.path.join(copy_dir, "%s_%d%s" % (stem, index, ext))
                index += 1
        if not os.path.exists(target):
            shutil.copyfile(path, target)
        path = target
    if relative:
        try:
            return _forward(os.path.relpath(path, mtlx_dir))
        except ValueError:  # different drive
            pass
    return _forward(path)


_CONSTANT_CATEGORIES = ("constant_float", "constant_color3", "constant_color4")
_SKIP_DEFAULT_TYPES = ("filename", "surfaceshader",
                       "displacementshader", "volumeshader", "material")

# defaultgeomprop -> (node, interface input, value)
_GEOM_DEFAULTS = {
    "Pobject": ("position", "space", "object"),
    "Pworld": ("position", "space", "world"),
    "Nobject": ("normal", "space", "object"),
    "Nworld": ("normal", "space", "world"),
    "Tobject": ("tangent", "space", "object"),
    "Tworld": ("tangent", "space", "world"),
    "UV0": ("texcoord", "index", "0"),
}

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _node_definition(name):
    try:
        return _main()._MTLX_NODE_DEFS.get(name)
    except (RuntimeError, AttributeError):
        return None


def _canonical_def(name):
    """ND_standard_surface_surfaceshader_100 -> ND_standard_surface_surfaceshader
    when the unversioned (default) NodeDef is known."""
    if not name:
        return name
    base = re.sub(r"_\d+$", "", name)
    known = getattr(_main(), "_MTLX_ALL_NODEDEF_NAMES", set())
    if base != name and (base in known or _node_definition(base) is not None):
        return base
    return name


def _needs_nodedef(category, node_type, node_def_name):
    """Standard-form nodes resolve by category + type; only add nodedef= when
    the definition name is not the default ND_<category>_<type>."""
    if not node_def_name:
        return False
    return node_def_name != "ND_%s_%s" % (category, node_type)


def build_mtlx_document(request, material_name, mtlx_dir, relative=True,
                        copy_textures=False):
    """Turn a serialized graph request into a flat MaterialX XML tree.

    Every node lists ALL of its inputs with explicit values (Unreal Engine
    does not know the NodeDef defaults).

    Returns (xml_root, surface_material_name).
    """
    graph = request["graph"]
    root_data = graph["root"]
    material_name = safe_identifier(material_name)
    category_of_root = root_data["category"]
    doc = ET.Element("materialx", {
        "version": "1.38" if (category_of_root == "standard_surface"
                              and not graph.get("nodes")) else "1.39"})
    used = {material_name}
    names = {}
    copy_dir = os.path.join(mtlx_dir, "textures") if copy_textures else None

    def unique(base):
        base = safe_identifier(base)
        name, index = base, 1
        while name in used:
            name = "%s_%d" % (base, index)
            index += 1
        used.add(name)
        return name

    def file_value(value):
        return _mtlx_path_value(value, mtlx_dir, relative, copy_dir)

    def add_input(parent, item):
        attrs = {"name": item["name"], "type": item["type"]}
        connection = item.get("connection")
        if connection:
            attrs["nodename"] = names[connection["node"]]
            if connection.get("output") and connection["output"] != "out":
                attrs["output"] = connection["output"]
        elif item.get("value") is not None:
            value = str(item["value"])
            if item["type"] == "filename":
                value = file_value(value)
            attrs["value"] = value
            if item.get("colorspace"):
                attrs["colorspace"] = item["colorspace"]
        else:
            return
        ET.SubElement(parent, "input", attrs)

    geom_nodes = {}

    def geom_node(geomprop, before=None):
        tag, input_name, input_value = _GEOM_DEFAULTS[geomprop]
        if tag == "texcoord" and request.get("uv_geomprop"):
            resolved_value = request["uv_geomprop"]
            cache_key = ("geompropvalue", "geomprop", resolved_value)
            if cache_key in geom_nodes:
                return geom_nodes[cache_key]
            name = unique("geom_uv")
            element = ET.Element("geompropvalue", {
                "name": name, "type": "vector2"})
            ET.SubElement(element, "input", {
                "name": "geomprop", "type": "string",
                "value": resolved_value})
            if before is not None and before in list(doc):
                doc.insert(list(doc).index(before), element)
            else:
                doc.append(element)
            geom_nodes[cache_key] = name
            return name
        resolved_value = (
            str(request.get("uv_index", 0))
            if tag == "texcoord" else input_value)
        cache_key = (tag, input_name, resolved_value)
        if cache_key in geom_nodes:
            return geom_nodes[cache_key]
        name = unique("geom_%s" % tag)
        element = ET.Element(tag, {
            "name": name,
            "type": "vector2" if tag == "texcoord" else "vector3"})
        ET.SubElement(element, "input", {
            "name": input_name,
            "type": "integer" if tag == "texcoord" else "string",
            "value": resolved_value})
        if before is not None and before in list(doc):
            doc.insert(list(doc).index(before), element)
        else:
            doc.append(element)
        geom_nodes[cache_key] = name
        return name

    def add_nodedef_defaults(parent, node_def_name):
        """Explicit value (or geometry node) for every input not yet set."""
        definition = _node_definition(node_def_name)
        if not definition:
            return
        present = {child.get("name") for child in parent
                   if _local(child.tag) == "input"}
        for item in definition.get("inputs", []):
            if item["name"] in present:
                continue
            geomprop = item.get("defaultgeomprop")
            if item.get("value") is None:
                if (geomprop in _GEOM_DEFAULTS
                        and item["type"] in ("vector2", "vector3")):
                    ET.SubElement(parent, "input", {
                        "name": item["name"], "type": item["type"],
                        "nodename": geom_node(geomprop, before=parent)})
                continue
            if item["type"] in _SKIP_DEFAULT_TYPES:
                continue
            ET.SubElement(parent, "input", {
                "name": item["name"], "type": item["type"],
                "value": str(item["value"])})

    # Nodes first (document level), then the surface, then the material.
    for node_data in graph.get("nodes", []):
        names[node_data["id"]] = unique(node_data["name"])
    for node_data in graph.get("nodes", []):
        category = node_data["category"]
        node_def_name = _canonical_def(node_data.get("node_def", ""))
        if category in _CONSTANT_CATEGORIES:
            category = "constant"
        element = ET.SubElement(doc, category, {
            "name": names[node_data["id"]], "type": node_data["type"]})
        if _needs_nodedef(category, node_data["type"], node_def_name):
            element.set("nodedef", node_def_name)
        if node_data["type"] == "multioutput":
            for output in node_data.get("outputs", []):
                ET.SubElement(element, "output", {
                    "name": output["name"], "type": output["type"]})
        for item in node_data.get("inputs", []):
            add_input(element, item)
        add_nodedef_defaults(element, node_def_name)

    surface_name = unique("SR_" + material_name)
    surface = ET.SubElement(doc, category_of_root, {
        "name": surface_name,
        "type": root_data.get("type") or "surfaceshader",
    })
    if root_data.get("node_def"):
        surface.set("nodedef", _canonical_def(root_data["node_def"]))
    for item in root_data.get("inputs", []):
        add_input(surface, item)
    add_nodedef_defaults(surface, root_data.get("node_def", ""))

    material = ET.SubElement(
        doc, "surfacematerial", {"name": material_name, "type": "material"})
    ET.SubElement(material, "input", {
        "name": "surfaceshader", "type": "surfaceshader",
        "nodename": surface_name})

    displacement_data = graph.get("displacement")
    if displacement_data:
        displacement_name = unique("DISP_" + material_name)
        displacement = ET.SubElement(doc, displacement_data["category"], {
            "name": displacement_name,
            "type": displacement_data.get("type") or "displacementshader",
        })
        for item in displacement_data.get("inputs", []):
            add_input(displacement, item)
        add_nodedef_defaults(displacement, displacement_data.get("node_def", ""))
        ET.SubElement(material, "input", {
            "name": "displacementshader", "type": "displacementshader",
            "nodename": displacement_name})
    return doc, material_name


def write_mtlx(doc, path):
    ET.indent(doc, space="  ")
    ET.ElementTree(doc).write(path, encoding="utf-8", xml_declaration=True)


# ---------------------------------------------------------------------------
# pxr helper process: attach the .mtlx materials to the exported USD
# ---------------------------------------------------------------------------
LINK_WORKER_SRC = r'''
import sys, json, os, re, traceback
from pxr import Usd, UsdShade, Sdf

with open(sys.argv[1], "r", encoding="utf-8") as f:
    job = json.load(f)
result = {"linked": [], "embedded": False, "warnings": []}
try:
    stage = Usd.Stage.Open(job["usd_path"])
    materials = {}
    for prim in stage.Traverse():
        if prim.IsA(UsdShade.Material):
            materials.setdefault(prim.GetName(), prim)
    for item in job["materials"]:
        prim = materials.get(item["safe"])
        if prim is None:
            result["warnings"].append(
                "No USD Material prim for %s (unused or not exported)" %
                item["name"])
            continue
        prim.GetReferences().AddReference(Sdf.Reference(
            item["mtlx_rel"], Sdf.Path("/MaterialX/Materials/" + item["mtlx_material"])))
        result["linked"].append(item["name"])
    if result["linked"] and job.get("embed"):
        problems = []
        for item in job["materials"]:
            prim = materials.get(item["safe"])
            if prim is None:
                continue
            if not list(prim.GetChildren()) and not UsdShade.Material(
                    prim).GetOutputs():
                problems.append(item["name"])
        if problems:
            result["warnings"].append(
                "The MaterialX file format plugin could not open the .mtlx "
                "for: %s. The USD keeps references to the .mtlx files instead "
                "of an embedded node graph." % ", ".join(problems))
            stage.GetRootLayer().Save()
        else:
            flat = stage.Flatten()
            flat.Export(job["usd_path"])
            result["embedded"] = True
    else:
        stage.GetRootLayer().Save()
except Exception:
    result["error"] = traceback.format_exc()
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump(result, f)
'''


def _run_link_worker(job, work_dir):
    main = _main()
    python = main.find_python()
    env = os.environ.copy()
    if os.path.abspath(python) != os.path.abspath(sys.executable):
        env.pop("PYTHONHOME", None)
    worker_path = os.path.join(work_dir, "mtlx_export_link_worker.py")
    job_path = os.path.join(work_dir, "mtlx_export_job.json")
    result_path = os.path.join(work_dir, "mtlx_export_result.json")
    with open(worker_path, "w", encoding="utf-8") as handle:
        handle.write(LINK_WORKER_SRC)
    with open(job_path, "w", encoding="utf-8") as handle:
        json.dump(job, handle, indent=2)
    if os.path.isfile(result_path):
        os.remove(result_path)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    process = subprocess.run(
        [python, worker_path, job_path, result_path],
        capture_output=True, text=True, env=env, timeout=600,
        creationflags=flags)
    if not os.path.isfile(result_path):
        raise RuntimeError(
            "USD link helper failed (pxr not available to Blender's Python?): "
            + (process.stderr or process.stdout or "").strip()[-400:])
    with open(result_path, "r", encoding="utf-8") as handle:
        return json.load(handle)


# ---------------------------------------------------------------------------
# properties / operator / panels
# ---------------------------------------------------------------------------
class MTLXExportProps(bpy.types.PropertyGroup):
    usd_path: bpy.props.StringProperty(
        name="USD File", subtype='FILE_PATH', default="//export/scene.usda",
        options={'PATH_SUPPORTS_BLEND_RELATIVE'},
        description="USD file to write (.usd, .usda or .usdc)")
    mtlx_dir: bpy.props.StringProperty(
        name="MaterialX Folder", subtype='DIR_PATH', default="",
        options={'PATH_SUPPORTS_BLEND_RELATIVE'},
        description="Folder for the .mtlx files (empty = 'materials' next to the USD)")
    frame_range: bpy.props.EnumProperty(
        name="Frame Range",
        items=[
            ('SCENE', "Scene", "Use the scene's Start and End frame"),
            ('CUSTOM', "Custom", "Use the Start and End frame below"),
        ],
        default='SCENE')
    frame_start: bpy.props.IntProperty(
        name="Start", default=0, description="First frame of the Custom range")
    frame_end: bpy.props.IntProperty(
        name="End", default=250, description="Last frame of the Custom range")
    selected_only: bpy.props.BoolProperty(
        name="Selected objects only", default=False)
    export_lights: bpy.props.BoolProperty(
        name="Lights", default=True,
        description="Export light objects (point, sun, spot, area)")
    export_world: bpy.props.BoolProperty(
        name="Environment light (World)", default=True,
        description="Export the World as a dome (environment) light")
    export_cameras: bpy.props.BoolProperty(
        name="Cameras", default=True, description="Export camera objects")
    y_up: bpy.props.BoolProperty(
        name="Y-up axis", default=True,
        description=(
            "Write the USD with Y as the up axis (Blender's Z-up scene is "
            "converted). Off = Z-up"))
    bake_whole_graph: bpy.props.BoolProperty(
        name="Bake whole graph to image", default=False,
        description=(
            "Off: the MaterialX node graph is written as nodes. On: every "
            "float/color/vector input of the surface that is connected or "
            "differs from the NodeDef default is baked to an image in the "
            "textures folder, constants included (constants become tiny "
            "1x1 images; untouched defaults stay values). "
            "Normal and tangent inputs are not baked. Baked textures do "
            "not follow scene time"))
    embed_network: bpy.props.BoolProperty(
        name="Embed MaterialX network in USD", default=False,
        description=(
            "Write the MaterialX node graph (UsdShade ND_* nodes) into the USD "
            "itself. Off = the USD material references the .mtlx file "
            "(what Unreal Engine expects)"))
    relative_textures: bpy.props.BoolProperty(
        name="Relative texture paths", default=True,
        description="Store image paths relative to the .mtlx file")
    copy_textures: bpy.props.BoolProperty(
        name="Copy textures next to .mtlx", default=False,
        description="Copy source images to a 'textures' folder beside the .mtlx files")
    create_missing_uv: bpy.props.BoolProperty(
        name="Create missing UVs", default=False,
        description=(
            "Before exporting, generate a UV map (Smart UV Project / box "
            "projection) on exported meshes that have no UV map yet so "
            "MaterialX UVs exist in the USD"))
    status: bpy.props.StringProperty(name="Status", default="Idle")


def _material_mesh_users(scene, material):
    return [obj for obj in scene.objects
            if obj.type == "MESH"
            and any(slot.material == material for slot in obj.material_slots)]


def _set_texcoord_index(request, index, layer_names=None):
    """Set the UV index on auto-generated texcoord nodes only.

    Texcoord nodes the user placed themselves keep their own index. Nodes
    made from a UV Map node use the index of that node's own UV map.
    """
    for node in request["graph"].get("nodes", []):
        if node.get("category") != "texcoord" or not node.get("auto_uv"):
            continue
        node_index = index
        uv_map = node.get("uv_map")
        if uv_map and layer_names and uv_map in layer_names:
            node_index = layer_names.index(uv_map)
        for item in node.get("inputs", []):
            if item.get("name") == "index":
                item["value"] = str(node_index)


def _texcoord_to_geomprop(request, export_names):
    """Turn texcoord nodes into geompropvalue nodes named after the UV map.

    export_names are the UV names as written to the USD: the UV map set as
    active render is 'st', the others keep their name.
    """
    for node in request["graph"].get("nodes", []):
        if node.get("category") != "texcoord":
            continue
        index = 0
        for item in node.get("inputs", []):
            if item.get("name") == "index":
                try:
                    index = int(float(item.get("value", 0)))
                except (TypeError, ValueError):
                    index = 0
        if 0 <= index < len(export_names):
            name = export_names[index]
        else:
            name = "st"
        type_name = node.get("type", "vector2")
        node["node_def"] = "ND_geompropvalue_" + type_name
        node["category"] = "geompropvalue"
        node["inputs"] = [{
            "name": "geomprop", "type": "string", "value": name}]


def _bake_connected_inputs(main, request, work_dir, texture_dir, label):
    """Bake the node-driven surface inputs of one material to textures.

    Runs the same MaterialX TextureBaker worker as the Bake button in a
    separate Python process (blocks Blender until it is done). Returns the
    worker's inputs: {name: {"kind": "texture" | "value", ...}}.
    """
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(texture_dir, exist_ok=True)
    python = main.find_python()
    env = os.environ.copy()
    if os.path.abspath(python) != os.path.abspath(sys.executable):
        env.pop("PYTHONHOME", None)
    env["PYTHONUNBUFFERED"] = "1"
    stem = re.sub(r"[^A-Za-z0-9_-]", "_", label)
    worker_path = os.path.join(work_dir, "mtlx_graph_bake_worker.py")
    request_path = os.path.join(work_dir, stem + "_export_bake_request.json")
    result_path = os.path.join(work_dir, stem + "_export_bake_result.json")
    job = dict(request)
    job["output_dir"] = os.path.abspath(texture_dir)
    with open(worker_path, "w", encoding="utf-8") as handle:
        handle.write(main.GRAPH_BAKE_WORKER_SRC)
    with open(request_path, "w", encoding="utf-8") as handle:
        json.dump(job, handle)
    with open(result_path, "w", encoding="utf-8") as handle:
        json.dump({}, handle)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    process = subprocess.run(
        [python, worker_path, request_path, result_path],
        capture_output=True, text=True, env=env, timeout=1800,
        creationflags=flags)
    if process.returncode != 0:
        raise RuntimeError("MaterialX bake failed: " + (
            process.stderr or process.stdout or "").strip()[-400:])
    with open(result_path, "r", encoding="utf-8") as handle:
        result = json.load(handle)
    if result.get("error"):
        raise RuntimeError("MaterialX bake failed: " + str(result["error"])[-400:])
    for key in ("source_mtlx", "baked_mtlx"):
        path = result.get(key)
        if path and os.path.isfile(path):
            os.remove(path)
    return result.get("inputs", {})


_CONSTANT_IMAGE_SIZE = 1
_NO_IMAGE_NAMES = ("normal", "tangent")


def _literal_floats(text):
    try:
        return [float(part) for part in
                str(text).replace(",", " ").split()]
    except ValueError:
        return None


def _write_constant_image(path, values, is_color, size=_CONSTANT_IMAGE_SIZE):
    """Write a solid-colour PNG (values sRGB-encoded for colours, raw for
    scalars). Returns True when written."""
    import bpy
    channels = [min(max(v, 0.0), 1.0) for v in values]
    if is_color:
        def encode(v):
            return v * 12.92 if v <= 0.0031308 else 1.055 * (v ** (1 / 2.4)) - 0.055
        channels = [encode(v) for v in channels]
    while len(channels) < 3:
        channels.append(channels[-1])
    rgba = channels[:3] + [1.0]
    image = bpy.data.images.new("mtlx_const", size, size, alpha=False)
    try:
        image.colorspace_settings.name = "Non-Color"
        image.pixels.foreach_set(rgba * (size * size))
        image.filepath_raw = path
        image.file_format = "PNG"
        image.save()
    finally:
        bpy.data.images.remove(image)
    return os.path.isfile(path)


def _bake_constants_to_images(request, baked, texture_dir):
    """Whole-graph bake: also turn constant inputs into image nodes.

    Covers connected branches that collapsed to a constant (the baker returns a
    value for them) and unconnected inputs the user changed from the NodeDef
    default. float / color3 / vector3 inputs only; normal and tangent inputs
    and untouched defaults stay plain values.
    """
    root = request["graph"]["root"]
    definition = None
    try:
        definition = _main()._mtlx_find_node_def(root.get("node_def", ""))
    except (RuntimeError, AttributeError):
        pass
    defaults = {item["name"]: item.get("value")
                for item in (definition or {}).get("inputs", [])}
    os.makedirs(texture_dir, exist_ok=True)
    result = dict(baked)
    for item in root.get("inputs", []):
        name = item["name"]
        kind = item.get("type")
        if kind not in ("float", "color3", "vector3"):
            continue
        if any(token in name for token in _NO_IMAGE_NAMES):
            continue
        data = baked.get(name)
        if item.get("connection"):
            if not (data and data.get("kind") == "value"):
                continue
            values = _literal_floats(data.get("value", ""))
        else:
            values = _literal_floats(item.get("value", ""))
            if values is None or values == _literal_floats(defaults.get(name, "")):
                continue
        if not values:
            continue
        path = os.path.abspath(os.path.join(
            texture_dir, "const_%s.png" % safe_identifier(name)))
        is_color = kind != "float"
        try:
            if not _write_constant_image(path, values, is_color):
                continue
        except (RuntimeError, OSError, ValueError):
            continue
        result[name] = {
            "kind": "texture", "path": path, "type": kind,
            "colorspace": "srgb_texture" if is_color else "raw"}
        item["connection"] = {"node": "__const__", "output": "out", "type": kind}
        item.pop("value", None)
    return result


def _apply_baked_inputs(request, baked):
    """Replace node-driven surface inputs by baked image nodes (or values).

    Normal and tangent inputs stay as graphs. Nodes that nothing uses any more
    are dropped, so the .mtlx only holds the image nodes and what is left.
    """
    graph = request["graph"]
    root = graph["root"]
    extra = []
    for item in root.get("inputs", []):
        data = baked.get(item["name"])
        if data is None or not item.get("connection"):
            continue
        if "normal" in item["name"] or "tangent" in item["name"]:
            continue
        if data.get("kind") == "texture":
            image_id = "baked_" + safe_identifier(item["name"])
            is_color = item["type"] != "float"
            extra.append({
                "id": image_id, "name": image_id,
                "node_def": "ND_image_%s" % item["type"],
                "category": "image", "type": item["type"],
                "inputs": [{
                    "name": "file", "type": "filename",
                    "value": data["path"],
                    "colorspace": data.get("colorspace")
                    or ("srgb_texture" if is_color else "raw"),
                }],
                "outputs": [{"name": "out", "type": item["type"]}],
            })
            item.pop("value", None)
            item["connection"] = {
                "node": image_id, "output": "out", "type": item["type"]}
        elif data.get("kind") == "value":
            item.pop("connection", None)
            item["value"] = str(data.get("value", ""))

    all_nodes = {node["id"]: node for node in graph.get("nodes", [])}
    for node in extra:
        all_nodes[node["id"]] = node
    keep = set()

    def visit(node_id):
        if node_id in keep or node_id not in all_nodes:
            return
        keep.add(node_id)
        for input_item in all_nodes[node_id].get("inputs", []):
            connection = input_item.get("connection")
            if connection:
                visit(connection["node"])

    owners = [root]
    if graph.get("displacement"):
        owners.append(graph["displacement"])
    for owner in owners:
        for input_item in owner.get("inputs", []):
            connection = input_item.get("connection")
            if connection:
                visit(connection["node"])
    graph["nodes"] = [node for node_id, node in all_nodes.items()
                      if node_id in keep]
    return request


def _invert_specular(request, enabled):
    """OpenPBR only: specular_weight -> 1 - value.

    Standard Surface is never touched. Constants are inverted in place; a
    connected value gets a subtract node (1 - upstream) in front of the input.
    """
    if not enabled:
        return
    root = request["graph"]["root"]
    if (root.get("category") != "open_pbr_surface"
            and "open_pbr_surface" not in root.get("node_def", "")):
        return
    graph = request["graph"]
    for item in graph["root"].get("inputs", []):
        if item["name"] != "specular_weight":
            continue
        if item.get("type") != "float":
            continue
        if item.get("connection"):
            if _node_definition("ND_subtract_float") is None:
                continue
            sub_id = "invert_" + item["name"]
            graph.setdefault("nodes", []).append({
                "id": sub_id, "name": sub_id, "category": "subtract",
                "type": "float", "node_def": "ND_subtract_float",
                "inputs": [
                    {"name": "in1", "type": "float", "value": "1.0"},
                    {"name": "in2", "type": "float",
                     "connection": dict(item["connection"])},
                ],
                "outputs": [{"name": "out", "type": "float"}],
            })
            item["connection"] = {
                "node": sub_id, "output": "out", "type": "float"}
        elif item.get("value") is not None:
            try:
                item["value"] = repr(1.0 - float(item["value"]))
            except (TypeError, ValueError):
                pass


def _collect_materials(objects):
    main = _main()
    materials = {}
    for obj in objects:
        for slot in getattr(obj, "material_slots", ()):
            material = slot.material
            if (material is None or material.as_pointer() in materials
                    or not main._mtlx_surface_roots(material)):
                continue
            materials[material.as_pointer()] = material
    return sorted(materials.values(), key=lambda item: item.name.lower())


class MTLXEXPORT_OT_usd(bpy.types.Operator):
    bl_idname = "mtlx_export.usd"
    bl_label = "Export USD + MaterialX"
    bl_description = (
        "Export the scene to USD and every MaterialX material as a .mtlx "
        "node graph (no texture baking)")

    active_only: bpy.props.BoolProperty(
        name="Active material .mtlx only", default=False, options={'HIDDEN'})

    def execute(self, context):
        main = _main()
        scene = context.scene
        s = scene.mtlx_export
        settings = scene.usdbake
        try:
            if not main._MTLX_NODE_DEFS:
                main._mtlx_register_node_defs(main._mtlx_library_setting(settings))
        except (OSError, RuntimeError, ValueError) as error:
            self.report({'ERROR'}, "MaterialX libraries not loaded: %s" % error)
            return {'CANCELLED'}

        usd_path = bpy.path.abspath(s.usd_path)
        if not usd_path.lower().endswith((".usd", ".usda", ".usdc")):
            usd_path += ".usda"
        mtlx_dir = (bpy.path.abspath(s.mtlx_dir) if s.mtlx_dir
                    else os.path.join(os.path.dirname(usd_path), "materials"))
        mtlx_dir = os.path.abspath(mtlx_dir)

        if self.active_only:
            active = main._mtlx_find_active_material(context)
            materials = ([active] if active is not None
                         and main._mtlx_surface_roots(active) else [])
            objects = _material_mesh_users(scene, active) if active is not None else []
        else:
            objects = (list(context.selected_objects) if s.selected_only
                       else list(scene.objects))
            materials = _collect_materials(objects)
        if not materials:
            self.report({'ERROR'}, "No materials with a MaterialX graph found")
            return {'CANCELLED'}

        if s.create_missing_uv:
            seen_meshes = set()
            for obj in objects:
                mesh = getattr(obj, "data", None)
                if getattr(obj, "type", "") != "MESH" or mesh is None:
                    continue
                ptr = mesh.as_pointer() if hasattr(mesh, "as_pointer") else id(mesh)
                if ptr in seen_meshes:
                    continue
                seen_meshes.add(ptr)
                if not settings.ignore_uv_requirement:
                    main._mtlx_ensure_uv_layer(mesh)
                main._mtlx_create_missing_uv(context, obj)

        os.makedirs(mtlx_dir, exist_ok=True)
        if not self.active_only:
            os.makedirs(os.path.dirname(usd_path), exist_ok=True)

        exported, warnings, used_names = [], [], set()
        for material in materials:
            try:
                root = main._mtlx_selected_surface_root(material)
                displacement = main._mtlx_selected_displacement_root(material)
                request = main._mtlx_graph_request(
                    root, mtlx_dir, settings.res, main._mtlx_library_setting(settings),
                    material.name, displacement_root=displacement,
                    frame_value=scene.frame_current,
                    keep_frame_node=(settings.frame_mode == "NODE"),
                    allow_multi_uv=True)
                all_users = _material_mesh_users(scene, material)
                if s.selected_only and not self.active_only:
                    obj_set = set(objects)
                    users = [u for u in all_users if u in obj_set] or all_users
                else:
                    users = all_users
                uv_index = 0
                layer_names = []
                export_names = []
                if users:
                    if s.create_missing_uv and not users[0].data.uv_layers:
                        if not settings.ignore_uv_requirement:
                            main._mtlx_ensure_uv_layer(users[0].data)
                        main._mtlx_create_missing_uv(context, users[0])
                    export_names = main._mtlx_uv_export_names(users[0].data)
                    uv_name = main._mtlx_request_uv_name(
                        request, users[0].data,
                        convert=not settings.ignore_uv_requirement)
                    layer_names = [layer.name
                                   for layer in users[0].data.uv_layers]
                    if uv_name in layer_names:
                        uv_index = layer_names.index(uv_name)
                request["uv_index"] = uv_index
                _set_texcoord_index(request, uv_index, layer_names)
                _invert_specular(request, settings.invert_specular_weight)
                if s.bake_whole_graph:
                    bake_request = main._mtlx_graph_request(
                        root, mtlx_dir, settings.res,
                        main._mtlx_library_setting(settings), material.name,
                        displacement_root=displacement,
                        frame_value=scene.frame_current,
                        keep_frame_node=(settings.frame_mode == "NODE"))
                    if users and settings.geomprop_uv_in_bake:
                        main._mtlx_geomprop_uv_to_texcoord(
                            bake_request, users[0].data)
                    main._mtlx_split_attribute_inputs(bake_request)
                    bake_request["uv_index"] = uv_index
                    _set_texcoord_index(bake_request, uv_index, layer_names)
                    _invert_specular(bake_request,
                                     settings.invert_specular_weight)
                    try:
                        baked = _bake_connected_inputs(
                            main, bake_request, main._mtlx_temp_dir(settings),
                            os.path.join(mtlx_dir, "textures"), material.name)
                        baked = _bake_constants_to_images(
                            request, baked, os.path.join(mtlx_dir, "textures"))
                        request = _apply_baked_inputs(request, baked)
                    except (OSError, RuntimeError, ValueError,
                            subprocess.SubprocessError) as error:
                        warnings.append(
                            "%s: bake whole graph skipped (%s)" % (
                                material.name, error))
                safe = safe_identifier(material.name)
                base, index = safe, 1
                while safe in used_names:
                    safe = "%s_%d" % (base, index)
                    index += 1
                used_names.add(safe)
                for node in request["graph"].get("nodes", []):
                    if node.get("category") != "geompropvalue":
                        continue
                    for item in node.get("inputs", []):
                        if (item.get("name") == "geomprop"
                                and item.get("value") in layer_names):
                            item["value"] = export_names[
                                layer_names.index(item["value"])]
                if not settings.uv_by_texcoord_index:
                    _texcoord_to_geomprop(request, export_names)
                    request["uv_geomprop"] = (
                        export_names[uv_index]
                        if 0 <= uv_index < len(export_names) else "st")
                doc, mtlx_material = build_mtlx_document(
                    request, safe, mtlx_dir, s.relative_textures,
                    s.copy_textures)
                mtlx_path = os.path.join(mtlx_dir, mtlx_material + ".mtlx")
                write_mtlx(doc, mtlx_path)
                exported.append({
                    "name": material.name,
                    "safe": safe_identifier(material.name),
                    "mtlx_material": mtlx_material,
                    "mtlx_abs": mtlx_path,
                })
            except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
                warnings.append("%s: %s" % (material.name, error))

        if not exported:
            s.status = "Export failed: " + "; ".join(warnings)
            self.report({'ERROR'}, s.status)
            return {'CANCELLED'}
        if self.active_only:
            s.status = "Wrote %s" % exported[0]["mtlx_abs"]
            self.report({'INFO'}, s.status)
            return {'FINISHED'}

        if s.frame_range == "CUSTOM":
            start_frame, end_frame = s.frame_start, s.frame_end
        else:
            start_frame, end_frame = scene.frame_start, scene.frame_end
        options = {
            "filepath": usd_path,
            "export_animation": True,
            "start": int(start_frame),
            "end": int(end_frame),
            "selected_objects_only": s.selected_only,
            "export_materials": True,
            "generate_preview_surface": False,
            "generate_materialx_network": False,
            "export_lights": s.export_lights,
            "export_cameras": s.export_cameras,
            "export_uvmaps": True,
            "convert_world_material": s.export_world,
            "convert_orientation": bool(s.y_up),
            "export_global_forward_selection": "NEGATIVE_Z",
            "export_global_up_selection": "Y",
        }
        supported = set(bpy.ops.wm.usd_export.get_rna_type().properties.keys())
        try:
            bpy.ops.wm.usd_export(
                **{key: value for key, value in options.items()
                   if key in supported})
        except RuntimeError as error:
            s.status = "Blender USD export failed: %s" % error
            self.report({'ERROR'}, s.status)
            return {'CANCELLED'}

        usd_dir = os.path.dirname(usd_path)
        for item in exported:
            try:
                relative = _forward(os.path.relpath(item["mtlx_abs"], usd_dir))
            except ValueError:
                relative = _forward(item["mtlx_abs"])
            if not relative.startswith((".", "/")) and ":" not in relative:
                relative = "./" + relative
            item["mtlx_rel"] = relative
        try:
            result = _run_link_worker({
                "usd_path": usd_path,
                "embed": bool(s.embed_network),
                "materials": exported,
            }, main._mtlx_temp_dir(settings))
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            warnings.append(
                "USD written and .mtlx files saved, but materials were not "
                "attached to the USD: %s" % error)
            result = {"linked": [], "warnings": []}
        if result.get("error"):
            warnings.append("USD link helper error: " + result["error"][-300:])
        warnings.extend(result.get("warnings", []))

        s.status = "Exported %d material(s) -> %s%s" % (
            len(exported), os.path.basename(usd_path),
            " (embedded)" if result.get("embedded") else " (referenced)")
        if warnings:
            for warning in warnings:
                print("MaterialX export:", warning)
            self.report({'WARNING'}, "%s; %d warning(s), see console" % (
                s.status, len(warnings)))
        else:
            self.report({'INFO'}, s.status)
        return {'FINISHED'}


def _draw_export(layout, context):
    s = context.scene.mtlx_export
    layout.prop(s, "usd_path")
    layout.prop(s, "mtlx_dir")
    layout.prop(s, "selected_only")
    box = layout.box()
    box.label(text="Also export:")
    row = box.row(align=True)
    row.prop(s, "export_lights", toggle=True)
    row.prop(s, "export_world", toggle=True)
    row.prop(s, "export_cameras", toggle=True)
    layout.prop(context.scene.usdbake, "principled_target")
    layout.prop(context.scene.usdbake, "res")
    layout.prop(s, "y_up")
    layout.prop(s, "bake_whole_graph")
    box = layout.box()
    box.label(text="Frame range (USD)")
    box.prop(s, "frame_range", expand=True)
    row = box.row(align=True)
    row.enabled = s.frame_range == "CUSTOM"
    row.prop(s, "frame_start")
    row.prop(s, "frame_end")
    if s.frame_range != "CUSTOM":
        box.label(text="Scene range used: %d - %d" % (
            context.scene.frame_start, context.scene.frame_end))
    layout.prop(s, "embed_network")
    layout.prop(s, "relative_textures")
    layout.prop(s, "copy_textures")
    layout.prop(s, "create_missing_uv")
    layout.operator(
        "mtlx_export.usd", text="Export USD + MaterialX", icon='EXPORT'
    ).active_only = False
    layout.operator(
        "mtlx_export.usd", text="Export Active Material .mtlx",
        icon='MATERIAL').active_only = True
    layout.label(text=s.status)


class MTLXEXPORT_PT_view3d(bpy.types.Panel):
    bl_label = "Export USD + MaterialX"
    bl_idname = "MTLXEXPORT_PT_view3d"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_parent_id = "USDBAKE_PT_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        _draw_export(self.layout, context)


_EXPORT_PREF_KEYS = (
    "y_up", "export_lights", "export_world", "export_cameras",
    "bake_whole_graph", "relative_textures", "copy_textures",
    "create_missing_uv", "embed_network", "frame_range",
    "frame_start", "frame_end")


class MTLXEXPORT_OT_apply_prefs(bpy.types.Operator):
    bl_idname = "mtlx_export.apply_prefs"
    bl_label = "Apply Export Defaults"
    bl_description = "Copy the export defaults from Add-on Preferences into this scene"

    def execute(self, context):
        prefs = _main()._mtlx_prefs()
        if prefs is None:
            self.report({'ERROR'}, "Add-on preferences not available")
            return {'CANCELLED'}
        s = context.scene.mtlx_export
        for key in _EXPORT_PREF_KEYS:
            setattr(s, key, getattr(prefs, "default_export_" + key))
        self.report({'INFO'}, "Export defaults applied to this scene")
        return {'FINISHED'}


def _draw_export_defaults(layout, context):
    layout.operator("mtlx_export.apply_prefs", icon='PREFERENCES')
    layout.label(text="Edit the defaults in Add-on Preferences")


class MTLXEXPORT_PT_defaults_view3d(bpy.types.Panel):
    bl_label = "Preference Defaults"
    bl_idname = "MTLXEXPORT_PT_defaults_view3d"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_parent_id = "MTLXEXPORT_PT_view3d"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        _draw_export_defaults(self.layout, context)


# A child panel must be registered after its parent (bl_parent_id).
_CLASSES = (
    MTLXEXPORT_OT_apply_prefs,
    MTLXExportProps,
    MTLXEXPORT_OT_usd,
    MTLXEXPORT_PT_view3d,
    MTLXEXPORT_PT_defaults_view3d,
)


def register(main_namespace=None):
    global _M
    if main_namespace is not None:
        _M = main_namespace
    unregister(keep_binding=True)
    for cls in _CLASSES:
        try:
            bpy.utils.register_class(cls)
        except Exception as error:  # e.g. parent panel was removed
            print("MaterialX export: could not register %s: %s" % (
                cls.__name__, error))
    bpy.types.Scene.mtlx_export = bpy.props.PointerProperty(type=MTLXExportProps)


def unregister(keep_binding=False):
    global _M
    if hasattr(bpy.types.Scene, "mtlx_export"):
        del bpy.types.Scene.mtlx_export
    for cls in reversed(_CLASSES):
        existing = getattr(bpy.types, cls.__name__, None)
        for candidate in {cls, existing}:
            if candidate is None:
                continue
            try:
                bpy.utils.unregister_class(candidate)
            except (RuntimeError, ValueError):
                pass
    if not keep_binding:
        _M = None
