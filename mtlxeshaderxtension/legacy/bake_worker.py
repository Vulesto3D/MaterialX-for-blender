"""legacy/bake_worker"""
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


# ---------------------------------------------------------------------------
# Worker script (runs in a separate Python with usd-core + MaterialX)
# ---------------------------------------------------------------------------


GRAPH_BAKE_WORKER_SRC = r'''
import json
import os
import re
import sys
import tempfile
import traceback

def safe_name(value):
    return re.sub(r"[^A-Za-z0-9_]", "_", value)

def add_default_bake_geometry(mx, mxR, baker, output_dir):
    geometry_handler = baker.getGeometryHandler()
    if geometry_handler.getMeshes():
        return None
    geometry_handler.addLoader(mxR.TinyObjLoader.create())
    fd, plane_path = tempfile.mkstemp(
        prefix=".mtlx_bake_", suffix=".obj", dir=output_dir)
    os.close(fd)
    try:
        with open(plane_path, "w", encoding="utf-8") as plane_file:
            plane_file.write(
                "v -1 -1 0\n"
                "v 1 -1 0\n"
                "v 1 1 0\n"
                "v -1 1 0\n"
                "vn 0 0 1\n"
                "vt 0 0\n"
                "vt 1 0\n"
                "vt 1 1\n"
                "vt 0 1\n"
                "f 1/1/1 2/2/1 3/3/1 4/4/1\n")
        if not geometry_handler.loadGeometry(mx.FilePath(plane_path), True):
            raise RuntimeError("Could not load default MaterialX bake geometry")
        baker.setGeometryHandler(geometry_handler)
    except Exception:
        if os.path.isfile(plane_path):
            os.remove(plane_path)
        raise
    return plane_path

def main():
    with open(sys.argv[1], "r", encoding="utf-8") as source_file:
        request = json.load(source_file)
    with open(sys.argv[2], "r", encoding="utf-8") as result_file:
        result = json.load(result_file)

    import MaterialX as mx
    from MaterialX import PyMaterialXRender as mxR
    from MaterialX import PyMaterialXRenderGlsl as mxG

    library_paths = request.get("library_paths", [])
    print("MaterialX python version:", mx.getVersionString())
    print("Library folders:", library_paths, flush=True)
    library_dirs = []
    for path in library_paths:
        if not os.path.isdir(path):
            raise RuntimeError("MaterialX library folder does not exist: " + path)
        for root, _, names in os.walk(path):
            if any(name.lower().endswith(".mtlx") for name in names):
                library_dirs.append(os.path.abspath(root))
    library_dirs = sorted(set(library_dirs), key=lambda path: (path.count(os.sep), path.lower()))

    stdlib = mx.createDocument()
    search_path = mx.getDefaultDataSearchPath()
    for path in library_dirs:
        search_path.append(mx.FilePath(path))
    for path in request.get("library_paths", []):
        search_path.append(mx.FilePath(path))
        if os.path.basename(os.path.normpath(path)).lower() == "libraries":
            search_path.append(mx.FilePath(os.path.dirname(path)))
    if library_dirs:
        mx.loadLibraries([mx.FilePath(path) for path in library_dirs], search_path, stdlib)
    else:
        mx.loadLibraries(mx.getDefaultDataLibraryFolders(), search_path, stdlib)

    graph = request["graph"]
    root_data = graph["root"]
    root_def = stdlib.getNodeDef(root_data["node_def"])
    if root_def is None:
        raise RuntimeError("MaterialX surface definition was not loaded: " + root_data["node_def"])
    if root_def.getType() != "surfaceshader":
        raise RuntimeError("Bake root is not a MaterialX surface shader: " + root_data["node_def"])

    document = mx.createDocument()
    document.setDataLibrary(stdlib)
    document.setColorSpace("lin_rec709")
    node_graph = document.addNodeGraph("NG_" + safe_name(root_data["name"]))
    graph_nodes = graph.get("nodes", [])
    node_names = {}

    for node_data in graph_nodes:
        node_def = stdlib.getNodeDef(node_data["node_def"])
        if node_def is None:
            raise RuntimeError(
                "MaterialX NodeDef was not loaded: %s (%s)" %
                (node_data["name"], node_data["node_def"]))
        node_name = node_graph.createValidChildName(safe_name(node_data["name"]))
        node = node_graph.addNode(
            node_data["category"], node_name, node_data["type"])
        node.setNodeDefString(node_data["node_def"])
        node_names[node_data["id"]] = node_name
        if node_data["type"] == "multioutput":
            for output in node_data.get("outputs", []):
                node.addOutput(output["name"], output["type"])
        for input_data in node_data.get("inputs", []):
            name = input_data["name"]
            input_type = input_data["type"]
            node_input = node.addInput(name, input_type)
            connection = input_data.get("connection")
            if connection:
                source_name = node_names.get(connection["node"])
                if source_name is None:
                    raise RuntimeError(
                        "MaterialX graph is not topologically ordered at " +
                        node_data["name"] + "." + name)
                node_input.setNodeName(source_name)
                if connection.get("output") and connection["output"] != "out":
                    node_input.setOutputString(connection["output"])
            elif input_data.get("value") is not None:
                node_input.setValueString(input_data["value"])
                if input_data.get("colorspace"):
                    node_input.setColorSpace(input_data["colorspace"])

    root_name = document.createValidChildName(safe_name(root_data["name"]))
    surface = document.addNode(root_data["category"], root_name, root_def.getType())
    surface.setNodeDefString(root_data["node_def"])
    for input_data in root_data.get("inputs", []):
        name = input_data["name"]
        node_input = surface.addInput(name, input_data["type"])
        connection = input_data.get("connection")
        if connection:
            source_name = node_names.get(connection["node"])
            if source_name is None:
                raise RuntimeError(
                    "MaterialX surface input references a missing node: " + name)
            source_type = connection["type"]
            output_name = "out_" + name
            output = node_graph.addOutput(output_name, source_type)
            output.setNodeName(source_name)
            if connection.get("output") and connection["output"] != "out":
                output.setOutputString(connection["output"])
            node_input.setNodeGraphString(node_graph.getName())
            node_input.setOutputString(output_name)
        elif input_data.get("value") is not None:
            node_input.setValueString(input_data["value"])

    material = document.addNode(
        "surfacematerial", document.createValidChildName(root_name + "_material"), "material")
    material.addInput("surfaceshader", "surfaceshader").setNodeName(surface.getName())

    displacement_data = graph.get("displacement")
    displacement_surface_name = None
    displacement_result = None
    if displacement_data is not None:
        displacement_inputs = {
            item["name"]: item
            for item in displacement_data.get("inputs", [])
        }
        displacement_input = displacement_inputs.get("displacement")
        if displacement_input is None or displacement_input.get("type") != "float":
            raise RuntimeError(
                "Only scalar MaterialX displacement is supported")
        scale_input = displacement_inputs.get("scale", {})
        if scale_input.get("connection"):
            raise RuntimeError(
                "MaterialX displacement scale must be a constant value")
        try:
            displacement_scale = float(scale_input.get("value", "1.0"))
        except (TypeError, ValueError):
            raise RuntimeError("Invalid MaterialX displacement scale")

        displacement_connection = displacement_input.get("connection")
        if displacement_connection:
            if displacement_connection.get("type") != "float":
                raise RuntimeError(
                    "Scalar MaterialX displacement needs a float input")
            source_name = node_names.get(displacement_connection["node"])
            if source_name is None:
                raise RuntimeError(
                    "MaterialX displacement references a missing node")
            convert_def = document.getNodeDef("ND_convert_float_color3")
            if convert_def is None:
                raise RuntimeError(
                    "MaterialX float-to-color conversion NodeDef is missing")
            convert_name = document.createValidChildName(
                root_name + "_displacement_color")
            convert_node = node_graph.addNode("convert", convert_name, "color3")
            convert_node.setNodeDefString("ND_convert_float_color3")
            convert_input = convert_node.addInput("in", "float")
            convert_input.setNodeName(source_name)
            if (displacement_connection.get("output")
                    and displacement_connection["output"] != "out"):
                convert_input.setOutputString(displacement_connection["output"])

            displacement_surface_name = document.createValidChildName(
                root_name + "_displacement_surface")
            displacement_surface = document.addNode(
                root_data["category"], displacement_surface_name,
                root_def.getType())
            displacement_surface.setNodeDefString(root_data["node_def"])
            base_color = displacement_surface.addInput("base_color", "color3")
            displacement_output = node_graph.addOutput(
                "out_displacement_color", "color3")
            displacement_output.setNodeName(convert_node.getName())
            base_color.setNodeGraphString(node_graph.getName())
            base_color.setOutputString("out_displacement_color")
            displacement_material = document.addNode(
                "surfacematerial",
                document.createValidChildName(
                    displacement_surface_name + "_material"),
                "material")
            displacement_material.addInput(
                "surfaceshader", "surfaceshader").setNodeName(
                    displacement_surface.getName())
        else:
            try:
                displacement_value = float(displacement_input.get("value", "0"))
            except (TypeError, ValueError):
                raise RuntimeError("Invalid MaterialX displacement value")
            displacement_result = {
                "kind": "value",
                "value": displacement_value,
                "scale": displacement_scale,
            }

    valid, message = document.validate()
    if not valid:
        raise RuntimeError("Generated MaterialX is invalid: " + str(message)[:1200])

    output_dir = os.path.abspath(request["output_dir"])
    os.makedirs(output_dir, exist_ok=True)
    source_path = os.path.join(output_dir, safe_name(root_data["name"]) + "_source.mtlx")
    mx.writeToXmlFile(document, source_path)
    output_mtlx = os.path.join(output_dir, safe_name(root_data["name"]) + "_baked.mtlx")
    base_type = getattr(mxR.BaseType, "UINT8", None)
    if base_type is None:
        base_type = getattr(mxR.BaseType, "UInt8")
    baker = mxG.TextureBaker.create(
        int(request["resolution"]), int(request["resolution"]), base_type)
    baker.writeDocumentPerMaterial(False)
    if hasattr(baker, "setOutputImagePath"):
        baker.setOutputImagePath(mx.FilePath(output_dir))
    plane_path = add_default_bake_geometry(
        mx, mxR, baker, output_dir)
    try:
        baker.bakeAllMaterials(document, search_path, mx.FilePath(output_mtlx))
    finally:
        if plane_path and os.path.isfile(plane_path):
            os.remove(plane_path)

    baked_doc = mx.createDocument()
    mx.readFromXmlFile(baked_doc, output_mtlx)
    baked_surface = baked_doc.getNode(root_name)
    if baked_surface is None:
        candidates = baked_doc.getNodes(root_data["category"])
        baked_surface = candidates[0] if candidates else None
    if baked_surface is None:
        raise RuntimeError("TextureBaker output has no baked surface shader")

    def extract_baked_input(shader, name):
        baked_input = shader.getInput(name)
        if baked_input is None:
            return None
        image_node = None
        graph_name = baked_input.getNodeGraphString()
        if graph_name:
            baked_graph = baked_doc.getNodeGraph(graph_name)
            output = baked_graph.getOutput(baked_input.getOutputString()) if baked_graph else None
            image_node = output.getConnectedNode() if output else None
        elif baked_input.getNodeName():
            image_node = baked_doc.getNode(baked_input.getNodeName())
        hops = 0
        while image_node is not None and hops < 16:
            if image_node.getCategory() in ("image", "tiledimage"):
                file_input = image_node.getInput("file")
                if file_input is None:
                    raise RuntimeError("Baked image has no file input for " + name)
                image_path = file_input.getValueString()
                candidates = (
                    image_path,
                    os.path.join(output_dir, image_path),
                    os.path.join(output_dir, os.path.basename(image_path)),
                )
                resolved = next((os.path.abspath(path) for path in candidates
                                 if os.path.isfile(path)), None)
                if resolved is None:
                    raise RuntimeError("TextureBaker did not write image: " + image_path)
                return {
                    "kind": "texture",
                    "path": resolved,
                    "type": baked_input.getType(),
                    "colorspace": file_input.getColorSpace() or "",
                }
            next_input = image_node.getInput("in")
            image_node = next_input.getConnectedNode() if next_input else None
            hops += 1
        if baked_input.getNodeName() or baked_input.getNodeGraphString():
            raise RuntimeError("Connected surface input was not baked: " + name)
        if baked_input.hasValueString():
            return {
                "kind": "value",
                "value": baked_input.getValueString(),
                "type": baked_input.getType(),
            }
        return None

    baked_inputs = {}
    for name in (item["name"] for item in root_data.get("inputs", [])):
        baked_input = extract_baked_input(baked_surface, name)
        if baked_input is not None:
            baked_inputs[name] = baked_input

    if displacement_surface_name is not None:
        baked_displacement_surface = baked_doc.getNode(
            displacement_surface_name)
        if baked_displacement_surface is None:
            raise RuntimeError(
                "TextureBaker output has no displacement bake surface")
        baked_displacement = extract_baked_input(
            baked_displacement_surface, "base_color")
        if baked_displacement is None:
            raise RuntimeError(
                "TextureBaker did not bake MaterialX displacement")
        if baked_displacement["kind"] == "texture":
            baked_displacement["type"] = "float"
            baked_displacement["colorspace"] = ""
        else:
            values = [value.strip() for value in
                      baked_displacement["value"].replace(",", " ").split()]
            if not values:
                raise RuntimeError(
                    "TextureBaker returned an empty displacement value")
            baked_displacement["value"] = float(values[0])
        baked_displacement["scale"] = displacement_scale
        displacement_result = baked_displacement

    result["surface_name"] = root_data["name"]
    result["surface_category"] = root_data["category"]
    result["inputs"] = baked_inputs
    result["uv_map"] = request.get("uv_map", "")
    if displacement_result is not None:
        result["displacement"] = displacement_result
    result["source_mtlx"] = source_path
    result["baked_mtlx"] = output_mtlx
    with open(sys.argv[2], "w", encoding="utf-8") as result_file:
        json.dump(result, result_file, indent=2)
    print("MATERIALX_GRAPH_BAKED=" + sys.argv[2])

if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
'''
