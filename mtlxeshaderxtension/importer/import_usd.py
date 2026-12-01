"""
import_usd.py - "Import USD" sub menu of the USD Bake N panel.

Imports a USD file into the scene. What is imported is chosen with check
boxes (meshes, materials, lights, cameras, environment light):

* Meshes / lights / cameras / environment come from Blender's own USD importer.
* Materials are read with pxr in a separate Python process (same approach as
  the export link step) and rebuilt as MaterialX node graphs in Blender
  (MaterialX nodes -> MaterialX Output). Materials Blender's importer made
  for the same names are replaced by the MaterialX version.

Everything the helper process writes goes to the Blender temp folder.
"""
import json
import math
import os
import re
import subprocess
import sys

import bpy
from ..common.mode import is_osl

_M = None  # the add-on API module (api.py), bound in register()


def _main():
    if _M is None:
        raise RuntimeError("MaterialX import is not bound to the main add-on")
    return _M


# ---------------------------------------------------------------------------
# helper process (needs pxr in the Python that find_python() returns)
# ---------------------------------------------------------------------------
IMPORT_WORKER_SRC = r'''
import sys, json, os, traceback

result = {"materials": [], "lights": {}, "warnings": []}
try:
    from pxr import Usd, UsdShade, Sdf

    with open(sys.argv[1], "r", encoding="utf-8") as f:
        job = json.load(f)

    # UsdPreview shader ids -> MaterialX NodeDef names
    USD_PREVIEW_IDS = {
        "UsdPreviewSurface": "ND_UsdPreviewSurface_surfaceshader",
        "UsdUVTexture": "ND_UsdUVTexture",
        "UsdTransform2d": "ND_UsdTransform2d",
        "UsdPrimvarReader_float": "ND_UsdPrimvarReader_float",
        "UsdPrimvarReader_float2": "ND_UsdPrimvarReader_vector2",
        "UsdPrimvarReader_float3": "ND_UsdPrimvarReader_vector3",
        "UsdPrimvarReader_int": "ND_UsdPrimvarReader_integer",
        "UsdPrimvarReader_string": "ND_UsdPrimvarReader_string",
    }

    def plain(value):
        if isinstance(value, Sdf.AssetPath):
            if value.resolvedPath:
                return value.resolvedPath
            p = value.path
            # USD cannot resolve a <UDIM> pattern (it is not a file), so it hands back the authored relative
            # path ('textures/x.<UDIM>.png'). Make it absolute against the USD file, like every other texture.
            if "<udim>" in p.lower() and not os.path.isabs(p) and not p.startswith("//"):
                p = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(job["usd_path"])), p))
            return p
        if isinstance(value, (bool, int, float, str)):
            return value
        try:
            return [float(x) for x in value]
        except TypeError:
            return str(value)

    stage = Usd.Stage.Open(job["usd_path"])
    if not stage:
        raise RuntimeError("Could not open " + job["usd_path"])

    if job.get("import_lights", True):
        for prim in stage.Traverse():
            tname = prim.GetTypeName()
            is_light = (
                tname in ("SphereLight", "DiskLight", "RectLight", "CylinderLight",
                          "DistantLight", "DomeLight", "PortalLight", "GeometryLight",
                          "PluginLight")
                or tname.endswith("Light")
                or prim.HasAttribute("inputs:intensity")
                or prim.HasAttribute("intensity")
            )
            if not is_light:
                continue
            linfo = {
                "name": prim.GetName(),
                "path": str(prim.GetPath()),
                "type": tname,
            }
            for aname in ("inputs:intensity", "intensity"):
                attr = prim.GetAttribute(aname)
                if attr and attr.IsValid() and attr.Get() is not None:
                    try:
                        linfo["intensity"] = float(attr.Get())
                        break
                    except (TypeError, ValueError):
                        pass
            for aname in ("inputs:exposure", "exposure"):
                attr = prim.GetAttribute(aname)
                if attr and attr.IsValid() and attr.Get() is not None:
                    try:
                        linfo["exposure"] = float(attr.Get())
                        break
                    except (TypeError, ValueError):
                        pass
            for aname in ("inputs:normalize", "normalize"):
                attr = prim.GetAttribute(aname)
                if attr and attr.IsValid() and attr.Get() is not None:
                    try:
                        linfo["normalize"] = bool(attr.Get())
                        break
                    except (TypeError, ValueError):
                        pass
            result["lights"][prim.GetName()] = linfo
            result["lights"][str(prim.GetPath())] = linfo

    if job.get("import_materials", True):
        def source_shader(compute):
            """First shader found for the render contexts mtlx, universal, karma
            (compute takes ONE context string per call)."""
            for context in ("mtlx", "", "karma"):
                try:
                    found = compute(context)
                except Exception:
                    continue
                shader = found[0] if isinstance(found, tuple) else found
                try:
                    if shader and shader.GetPrim().IsValid():
                        return shader
                except Exception:
                    continue
            return None

        for prim in stage.Traverse():
            if not prim.IsA(UsdShade.Material):
                continue
            material = UsdShade.Material(prim)
            surface = source_shader(material.ComputeSurfaceSource)
            displacement = source_shader(material.ComputeDisplacementSource)
            if surface is None:
                result["warnings"].append(
                    "%s: no surface shader found" % prim.GetName())
                continue
            nodes = {}

            def collect(shader_prim):
                key = str(shader_prim.GetPath())
                if key in nodes:
                    return key
                shader = UsdShade.Shader(shader_prim)
                shader_id = shader.GetShaderId() or ""
                node = {"node_def": USD_PREVIEW_IDS.get(shader_id, shader_id), "inputs": {}}
                nodes[key] = node
                for shader_input in shader.GetInputs():
                    name = shader_input.GetBaseName()
                    attributes = UsdShade.Utils.GetValueProducingAttributes(shader_input)
                    if not attributes:
                        continue
                    attribute = attributes[0]
                    if UsdShade.Output.IsOutput(attribute):
                        owner = attribute.GetPrim()
                        if owner.IsA(UsdShade.Shader):
                            node["inputs"][name] = {"connection": [
                                collect(owner), attribute.GetBaseName()]}
                        continue
                    value = attribute.Get()
                    if value is not None:
                        node["inputs"][name] = {"value": plain(value)}
                return key

            entry = {
                "name": prim.GetName(),
                "path": str(prim.GetPath()),
                "surface": collect(surface.GetPrim()),
                "displacement": (collect(displacement.GetPrim())
                                 if displacement is not None else None),
            }
            entry["nodes"] = nodes
            entry["users"] = []
            result["materials"].append(entry)

        # mesh prims -> bound material (used when Blender made no material for it)
        by_path = {entry["path"]: entry for entry in result["materials"]}
        for prim in stage.Traverse():
            if prim.GetTypeName() != "Mesh":
                continue
            bound = UsdShade.MaterialBindingAPI(prim).ComputeBoundMaterial()[0]
            if bound and str(bound.GetPath()) in by_path:
                by_path[str(bound.GetPath())]["users"].append(prim.GetName())
except Exception:
    result["error"] = traceback.format_exc()

with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump(result, f)
'''


# Blender's own USD importer crashes (uncaught C++ exception in
# UsdGeomPrimvar::ComputeFlattened) on meshes whose primvars/normals do not
# match their topology. This worker finds those and writes a small wrapper
# layer that blocks the broken attributes; Blender then imports the wrapper.
SANITIZE_WORKER_SRC = r'''
import sys, json, os, traceback

result = {"sanitized": "", "issues": []}
try:
    from pxr import Usd, UsdGeom, Sdf, Vt

    with open(sys.argv[1], "r", encoding="utf-8") as f:
        job = json.load(f)
    source = os.path.abspath(job["usd_path"])
    wrapper_path = job["wrapper_path"]

    try:
        import numpy
    except ImportError:
        numpy = None

    def index_range_ok(indices, size):
        if len(indices) == 0:
            return True
        if numpy is not None:
            array = numpy.asarray(indices)
            return int(array.min()) >= 0 and int(array.max()) < size
        return min(indices) >= 0 and max(indices) < size

    probe = Usd.Stage.Open(source)
    if not probe:
        raise RuntimeError("Could not open " + source)

    wrapper = Sdf.Layer.CreateNew(wrapper_path)
    wrapper.subLayerPaths.append(source)
    stage = Usd.Stage.Open(wrapper)
    stage.SetEditTarget(stage.GetRootLayer())

    times = [Usd.TimeCode.Default(), Usd.TimeCode.EarliestTime()]

    def first_value(attr):
        for time_code in times:
            value = attr.Get(time_code)
            if value is not None:
                return value
        return None

    def expected_count(interpolation, n_points, n_faces, n_corners, element_size):
        if interpolation == "constant":
            return element_size
        if interpolation == "uniform":
            return n_faces * element_size
        if interpolation == "faceVarying":
            return n_corners * element_size
        return n_points * element_size  # vertex / varying

    def check_array(label, values, indices, interpolation, element_size,
                    n_points, n_faces, n_corners):
        if values is None:
            return None
        count = expected_count(
            interpolation, n_points, n_faces, n_corners, element_size)
        if indices is not None and len(indices):
            if len(indices) != count:
                return "%s: %d indices, %s needs %d" % (
                    label, len(indices), interpolation, count)
            if not index_range_ok(indices, len(values)):
                return "%s: index out of range (%d values)" % (
                    label, len(values))
            return None
        if len(values) != count:
            return "%s: %d values, %s needs %d" % (
                label, len(values), interpolation, count)
        return None

    def visit(prim):
        if not prim.IsA(UsdGeom.Mesh):
            return
        mesh = UsdGeom.Mesh(prim)
        counts = first_value(mesh.GetFaceVertexCountsAttr())
        face_indices = first_value(mesh.GetFaceVertexIndicesAttr())
        points = first_value(mesh.GetPointsAttr())
        if counts is None or face_indices is None or points is None:
            return
        n_faces = len(counts)
        n_corners = len(face_indices)
        n_points = len(points)
        path = str(prim.GetPath())
        topology_problem = None
        if int(sum(counts)) != n_corners:
            topology_problem = "face counts (%d) do not match indices (%d)" % (
                int(sum(counts)), n_corners)
        elif not index_range_ok(face_indices, n_points):
            topology_problem = "face vertex index out of range"
        if topology_problem:
            prim.SetActive(False)
            result["issues"].append("%s: %s (mesh skipped)" % (
                path, topology_problem))
            return
        # normals attribute
        normals_attr = mesh.GetNormalsAttr()
        normals = first_value(normals_attr) if normals_attr else None
        if normals is not None:
            problem = check_array(
                "normals", normals, None, mesh.GetNormalsInterpolation(), 1,
                n_points, n_faces, n_corners)
            if problem:
                normals_attr.Block()
                result["issues"].append("%s: %s (blocked)" % (path, problem))
        # primvars
        for primvar in UsdGeom.PrimvarsAPI(prim).GetPrimvars():
            attr = primvar.GetAttr()
            values = first_value(attr)
            if values is None:
                continue
            try:
                size = len(values)
            except TypeError:
                continue
            indices = None
            if primvar.IsIndexed():
                indices = first_value(primvar.GetIndicesAttr())
            problem = check_array(
                "primvar " + primvar.GetPrimvarName(), values, indices,
                primvar.GetInterpolation(), max(1, primvar.GetElementSize()),
                n_points, n_faces, n_corners)
            if problem:
                attr.Block()
                if primvar.IsIndexed():
                    primvar.GetIndicesAttr().Block()
                result["issues"].append("%s: %s (blocked)" % (path, problem))

    for prim in stage.Traverse():
        visit(prim)
    for prototype in stage.GetPrototypes():
        for prim in Usd.PrimRange(prototype):
            visit(prim)

    if result["issues"]:
        stage.GetRootLayer().Save()
        result["sanitized"] = wrapper_path
    else:
        try:
            os.remove(wrapper_path)
        except OSError:
            pass
except Exception:
    result["error"] = traceback.format_exc()

with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump(result, f)
'''


def _run_sanitize_worker(usd_path):
    """Returns (path_to_import, issues). Falls back to the original file."""
    main = _main()
    work_dir = main._mtlx_temp_dir()
    python = main.find_python()
    env = os.environ.copy()
    if os.path.abspath(python) != os.path.abspath(sys.executable):
        env.pop("PYTHONHOME", None)
    worker_path = os.path.join(work_dir, "mtlx_sanitize_worker.py")
    job_path = os.path.join(work_dir, "mtlx_sanitize_job.json")
    result_path = os.path.join(work_dir, "mtlx_sanitize_result.json")
    wrapper_path = os.path.join(work_dir, "mtlx_import_checked.usda")
    with open(worker_path, "w", encoding="utf-8") as handle:
        handle.write(SANITIZE_WORKER_SRC)
    with open(job_path, "w", encoding="utf-8") as handle:
        json.dump({"usd_path": usd_path, "wrapper_path": wrapper_path}, handle)
    for stale in (result_path, wrapper_path):
        if os.path.isfile(stale):
            os.remove(stale)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    process = subprocess.run(
        [python, worker_path, job_path, result_path],
        capture_output=True, text=True, env=env, creationflags=flags,
        timeout=600)
    if not os.path.isfile(result_path):
        raise RuntimeError(
            "USD check produced no result (is pxr available?): %s" %
            (process.stderr or process.stdout)[-300:])
    with open(result_path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if data.get("error"):
        raise RuntimeError(data["error"][-300:])
    sanitized = data.get("sanitized", "")
    if sanitized and os.path.isfile(sanitized):
        return sanitized, data.get("issues", [])
    return usd_path, []


def _run_import_worker(usd_path, import_materials=True, import_lights=True):
    main = _main()
    work_dir = main._mtlx_temp_dir()
    python = main.find_python()
    env = os.environ.copy()
    if os.path.abspath(python) != os.path.abspath(sys.executable):
        env.pop("PYTHONHOME", None)
    worker_path = os.path.join(work_dir, "mtlx_import_worker.py")
    job_path = os.path.join(work_dir, "mtlx_import_job.json")
    result_path = os.path.join(work_dir, "mtlx_import_result.json")
    with open(worker_path, "w", encoding="utf-8") as handle:
        handle.write(IMPORT_WORKER_SRC)
    with open(job_path, "w", encoding="utf-8") as handle:
        json.dump({
            "usd_path": usd_path,
            "import_materials": bool(import_materials),
            "import_lights": bool(import_lights),
        }, handle)
    if os.path.isfile(result_path):
        os.remove(result_path)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    process = subprocess.run(
        [python, worker_path, job_path, result_path],
        capture_output=True, text=True, env=env, creationflags=flags,
        timeout=600)
    if not os.path.isfile(result_path):
        raise RuntimeError(
            "USD reader produced no result (is pxr available in Blender's "
            "Python?): %s" % (process.stderr or process.stdout)[-400:])
    with open(result_path, "r", encoding="utf-8") as handle:
        return json.load(handle)


# ---------------------------------------------------------------------------
# build MaterialX graphs in Blender
# ---------------------------------------------------------------------------
def _literal(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return " ".join(repr(float(item)) for item in value)
    return str(value)


def _node_depths(data):
    """Distance of every node from the surface root (root = 0)."""
    depths = {}
    stack = [(data["surface"], 0)]
    if data.get("displacement"):
        stack.append((data["displacement"], 0))
    while stack:
        key, depth = stack.pop()
        if depths.get(key, -1) >= depth:
            continue
        depths[key] = depth
        for item in data["nodes"][key]["inputs"].values():
            connection = item.get("connection")
            if connection and connection[0] in data["nodes"]:
                stack.append((connection[0], depth + 1))
    return depths


def _build_material(data, warnings):
    main = _main()
    name = data["name"]
    nodes = data["nodes"]
    definitions = {key: main._mtlx_find_node_def(node["node_def"])
                   for key, node in nodes.items()}
    if is_osl():
        # new way: Script nodes (OSL); each node is generated and compiled once
        from ..osl.materials import build_imported_material
        return build_imported_material(
            bpy.context, data, definitions, _node_depths(data), warnings)
    root_def = definitions.get(data["surface"])
    if root_def is None:
        warnings.append("%s: surface NodeDef '%s' is not in the MaterialX "
                        "library" % (name, nodes[data["surface"]]["node_def"]))
        return None
    material, root, mtlx_output = main._mtlx_new_material_scaffold(
        "mtlx_import_tmp", main._mtlx_node_class_id(root_def["name"]))
    tree = material.node_tree
    blender_nodes = {data["surface"]: root}
    depths = _node_depths(data)
    rows = {}
    for key, node in nodes.items():
        if key in blender_nodes:
            continue
        definition = definitions[key]
        if definition is None:
            warnings.append("%s: NodeDef '%s' not found, node skipped" % (
                name, node["node_def"]))
            continue
        bnode = tree.nodes.new(main._mtlx_node_class_id(definition["name"]))
        depth = depths.get(key, 1)
        row = rows.get(depth, 0)
        rows[depth] = row + 1
        bnode.location = (-900 - 380 * depth, -row * 480)
        blender_nodes[key] = bnode
    for key, bnode in blender_nodes.items():
        for input_name, item in nodes[key]["inputs"].items():
            socket = bnode.inputs.get(input_name)
            if socket is None:
                continue
            if "value" in item:
                try:
                    main._mtlx_set_socket_value(socket, _literal(item["value"]))
                except (TypeError, ValueError, AttributeError, KeyError):
                    warnings.append("%s: could not set %s.%s" % (
                        name, bnode.name, input_name))
                continue
            source_key, output_name = item["connection"]
            source = blender_nodes.get(source_key)
            if source is None:
                continue
            output = source.outputs.get(output_name)
            if output is None and len(source.outputs):
                output = source.outputs[0]
            if output is not None:
                tree.links.new(output, socket)
    displacement = blender_nodes.get(data.get("displacement"))
    if displacement is not None:
        tree.links.new(displacement.outputs[0], mtlx_output.inputs["Displacement"])
    return material


def _find_blender_material(name, before):
    """Material the Blender USD importer made for `name` in this import."""
    for candidate in bpy.data.materials:
        if candidate.name in before:
            continue
        if candidate.name == name or re.sub(r"\.\d{3}$", "", candidate.name) == name:
            return candidate
    return None


def _assign_by_binding(material, mesh_names):
    """Put `material` on imported objects named like the bound USD meshes."""
    count = 0
    for mesh_name in mesh_names:
        for obj in bpy.data.objects:
            if obj.type != 'MESH':
                continue
            if obj.name != mesh_name and re.sub(r"\.\d{3}$", "", obj.name) != mesh_name:
                continue
            if obj.material_slots:
                obj.material_slots[0].material = material
            else:
                obj.data.materials.append(material)
            count += 1
    return count


def _post_process_imported_lights(lights_dict, new_objects, new_lights, scale=0.01):
    """Restore authored USD light intensity (undoing Blender's M_PI factor) and scale."""
    if scale is None:
        scale = 0.01
    adjusted = 0
    processed_lights = set()

    light_items = []
    for obj in new_objects:
        if getattr(obj, "type", None) == 'LIGHT' and getattr(obj, "data", None):
            light_items.append((obj, obj.data))
    for light in new_lights:
        if light not in [l for _, l in light_items]:
            light_items.append((None, light))

    def _find_info(obj, light):
        if not lights_dict:
            return None
        candidates = []
        if obj is not None and getattr(obj, "name", None):
            oname = obj.name
            candidates.extend([oname, oname.split('.')[0]])
        if light is not None and getattr(light, "name", None):
            lname = light.name
            candidates.extend([lname, lname.split('.')[0]])
        for cand in candidates:
            if cand in lights_dict:
                return lights_dict[cand]
        for cand in candidates:
            for key, val in lights_dict.items():
                if key.endswith("/" + cand):
                    return val
        lower_map = {k.lower(): v for k, v in lights_dict.items()}
        for cand in candidates:
            if cand.lower() in lower_map:
                return lower_map[cand.lower()]
        unique_infos = {info["path"]: info for info in lights_dict.values() if isinstance(info, dict) and "path" in info}
        if len(unique_infos) == 1 and len(light_items) == 1:
            return next(iter(unique_infos.values()))
        return None

    for obj, light in light_items:
        if light in processed_lights:
            continue
        processed_lights.add(light)
        info = _find_info(obj, light) or {}

        # Determine true USD intensity (authored value from USD, or divide out Blender M_PI multiplier)
        if "intensity" in info:
            orig_usd = float(info["intensity"])
        else:
            ltype = getattr(light, "type", 'POINT')
            current_energy = getattr(light, "energy", 10.0)
            if ltype in ('AREA', 'SUN', 'SPOT'):
                orig_usd = current_energy / math.pi
            elif ltype == 'POINT':
                orig_usd = current_energy / (4.0 * math.pi)
            else:
                orig_usd = current_energy / math.pi

        # Apply user scale
        has_native_exposure = hasattr(light, "exposure")
        if has_native_exposure:
            light.energy = max(0.0, orig_usd * scale)
            if "exposure" in info:
                try:
                    light.exposure = float(info["exposure"])
                except (TypeError, ValueError):
                    pass
        else:
            exp = float(info.get("exposure", 0.0))
            light.energy = max(0.0, orig_usd * (2.0 ** exp) * scale)

        if hasattr(light, "normalize") and "normalize" in info:
            try:
                light.normalize = bool(info["normalize"])
            except (TypeError, ValueError):
                pass

        try:
            light["usd_intensity"] = orig_usd
            if "exposure" in info:
                light["usd_exposure"] = float(info["exposure"])
            if "normalize" in info:
                light["usd_normalize"] = bool(info["normalize"])
            light["usd_intensity_scale"] = float(scale)
            if obj is not None:
                obj["usd_intensity"] = orig_usd
        except Exception:
            pass

        adjusted += 1
        name = getattr(obj, "name", getattr(light, "name", "Light"))
        exp_val = getattr(light, "exposure", info.get("exposure"))
        norm_val = getattr(light, "normalize", info.get("normalize"))
        print(
            "MaterialX import: Light '%s' set to intensity %.2f (USD base %.2f * scale %g, exposure=%s, normalize=%s)"
            % (name, light.energy, orig_usd, scale, exp_val, norm_val)
        )

    return adjusted


_WORLD_OPTIONS = ("import_world_material", "import_dome_lights", "import_world")


class MTLXImportProps(bpy.types.PropertyGroup):
    usd_path: bpy.props.StringProperty(
        name="USD File", subtype='FILE_PATH', default="",
        options={'PATH_SUPPORTS_BLEND_RELATIVE'},
        description="USD file to import (.usd, .usda, .usdc, .usdz)")
    import_meshes: bpy.props.BoolProperty(name="Meshes", default=True)
    import_materials: bpy.props.BoolProperty(
        name="Materials (as MaterialX)", default=True,
        description="Rebuild the USD materials as MaterialX node graphs")
    import_lights: bpy.props.BoolProperty(name="Lights", default=True)
    light_intensity_scale: bpy.props.FloatProperty(
        name="Light Intensity Scale",
        description="Scale multiplier applied to imported light intensity (default 0.01)",
        default=0.01, min=0.0, soft_max=10.0)
    import_cameras: bpy.props.BoolProperty(name="Cameras", default=True)
    import_world: bpy.props.BoolProperty(
        name="Environment light (World)", default=True,
        description="Import dome / environment lights as the World")
    bake_after: bpy.props.BoolProperty(
        name="Bake to Principled after import", default=True,
        description="Run the MaterialX bake on the scene so the materials show in Blender")
    status: bpy.props.StringProperty(name="Status", default="Idle")


class MTLXIMPORT_OT_usd(bpy.types.Operator):
    bl_idname = "mtlx_import.usd"
    bl_label = "Import USD"
    bl_description = "Import the USD file with the chosen content"

    def execute(self, context):
        main = _main()
        scene = context.scene
        s = scene.mtlx_import
        settings = scene.usdbake
        path = os.path.abspath(bpy.path.abspath(s.usd_path)) if s.usd_path else ""
        if not os.path.isfile(path):
            self.report({'ERROR'}, "USD file not found")
            return {'CANCELLED'}
        if s.import_materials:
            try:
                if not main._MTLX_NODE_DEFS:
                    main._mtlx_register_node_defs(main._mtlx_library_setting(settings))
            except (OSError, RuntimeError, ValueError) as error:
                self.report({'ERROR'}, "MaterialX libraries not loaded: %s" % error)
                return {'CANCELLED'}

        warnings = []
        before_materials = {material.name for material in bpy.data.materials}
        before_objects = set(bpy.data.objects)
        before_lights = set(bpy.data.lights)
        if s.import_meshes or s.import_lights or s.import_cameras or s.import_world:
            import_path = path
            if s.import_meshes:
                try:
                    import_path, issues = _run_sanitize_worker(path)
                    for issue in issues[:8]:
                        warnings.append("USD fixed before import: " + issue)
                    if len(issues) > 8:
                        warnings.append(
                            "... and %d more USD problems fixed" %
                            (len(issues) - 8))
                except (OSError, RuntimeError, ValueError,
                        subprocess.SubprocessError) as error:
                    warnings.append(
                        "USD could not be checked before import (Blender "
                        "may crash on broken meshes): %s" % error)
            supported = set(bpy.ops.wm.usd_import.get_rna_type().properties.keys())
            options = {
                "filepath": import_path,
                "import_meshes": s.import_meshes,
                "import_lights": s.import_lights or s.import_world,
                "import_cameras": s.import_cameras,
                "import_materials": s.import_materials,
                "import_all_materials": s.import_materials,
            }
            if "light_intensity_scale" in supported:
                options["light_intensity_scale"] = 1.0
            for option in _WORLD_OPTIONS:
                if option in supported:
                    options[option] = s.import_world
                    break
            else:
                if s.import_world and not s.import_lights:
                    warnings.append(
                        "This Blender has no separate environment-light "
                        "option; enable Lights to import dome lights")
            try:
                bpy.ops.wm.usd_import(
                    **{key: value for key, value in options.items()
                       if key in supported})
            except RuntimeError as error:
                s.status = "Blender USD import failed: %s" % error
                self.report({'ERROR'}, s.status)
                return {'CANCELLED'}

        worker_result = {"materials": [], "lights": {}, "warnings": []}
        if s.import_materials or s.import_lights:
            try:
                worker_result = _run_import_worker(
                    path,
                    import_materials=bool(s.import_materials),
                    import_lights=bool(s.import_lights),
                )
            except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                warnings.append("USD inspection failed: %s" % error)
            if worker_result.get("error"):
                warnings.append("USD reader error: " + worker_result["error"][-300:])
            warnings.extend(worker_result.get("warnings", []))

        lights_adjusted = 0
        if s.import_lights:
            new_objects = [o for o in (set(bpy.data.objects) - before_objects) if getattr(o, "type", None) == 'LIGHT']
            new_lights = set(bpy.data.lights) - before_lights
            lights_adjusted = _post_process_imported_lights(
                worker_result.get("lights", {}),
                new_objects,
                new_lights,
                s.light_intensity_scale,
            )

        built = 0
        if s.import_materials:
            for data in worker_result.get("materials", []):
                material = _build_material(data, warnings)
                if material is None:
                    continue
                old = _find_blender_material(data["name"], before_materials)
                if old is not None:
                    old.user_remap(material)
                    bpy.data.materials.remove(old)
                else:
                    material.use_fake_user = True
                    assigned = _assign_by_binding(material, data.get("users", []))
                    if assigned:
                        material.use_fake_user = False
                material.name = data["name"]
                built += 1
            if built and s.bake_after and not is_osl():
                try:
                    bpy.ops.mtlx.bake_graph('INVOKE_DEFAULT', all_scene=True)
                except RuntimeError as error:
                    warnings.append("Bake not started: %s" % error)

        parts = []
        if s.import_materials:
            parts.append("%d MaterialX material(s)" % built)
        if s.import_lights and lights_adjusted:
            parts.append("%d light(s) adjusted" % lights_adjusted)
        summary = ", ".join(parts) if parts else "scene"
        s.status = "Imported %s (%s)" % (os.path.basename(path), summary)
        if s.import_materials and not built:
            warnings.append("No MaterialX materials were created")
        log_path = os.path.join(main._mtlx_temp_dir(), "mtlx_import_log.txt")
        try:
            with open(log_path, "w", encoding="utf-8") as handle:
                handle.write("\n".join(warnings) or "no warnings")
        except OSError:
            pass
        for warning in warnings:
            print("MaterialX import:", warning)
        if s.import_materials and not built:
            s.status = "Materials not imported: " + (warnings[0] if warnings else "")
            self.report({'ERROR'}, "%s (log: %s)" % (s.status[:200], log_path))
        elif warnings:
            self.report({'WARNING'}, "%s; %d warning(s), see console" % (
                s.status, len(warnings)))
        else:
            self.report({'INFO'}, s.status)
        return {'FINISHED'}


def _draw_import(layout, context):
    s = context.scene.mtlx_import
    layout.prop(s, "usd_path")
    box = layout.box()
    box.label(text="Import:")
    col = box.column(align=True)
    for name in ("import_meshes", "import_materials", "import_lights",
                 "import_cameras", "import_world"):
        col.prop(s, name)
        if name == "import_lights" and s.import_lights:
            sub = col.column(align=True)
            sub.prop(s, "light_intensity_scale", text="Light Intensity Scale")
    row = layout.row()
    row.enabled = s.import_materials and not is_osl()
    row.prop(s, "bake_after", text="Bake to Principled after import (No OSL)")
    layout.operator("mtlx_import.usd", text="Import USD", icon='IMPORT')
    layout.label(text=s.status)


class MTLXIMPORT_PT_view3d(bpy.types.Panel):
    bl_label = "Import USD"
    bl_idname = "MTLXIMPORT_PT_view3d"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_parent_id = "USDBAKE_PT_panel"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        _draw_import(self.layout, context)


_CLASSES = (MTLXImportProps, MTLXIMPORT_OT_usd,
            MTLXIMPORT_PT_view3d)


def register(main_namespace=None):
    global _M
    if main_namespace is not None:
        _M = main_namespace
    unregister(keep_binding=True)
    for cls in _CLASSES:
        try:
            bpy.utils.register_class(cls)
        except Exception as error:
            print("MaterialX import: could not register %s: %s" % (
                cls.__name__, error))
    bpy.types.Scene.mtlx_import = bpy.props.PointerProperty(type=MTLXImportProps)


def unregister(keep_binding=False):
    global _M
    if hasattr(bpy.types.Scene, "mtlx_import"):
        del bpy.types.Scene.mtlx_import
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
