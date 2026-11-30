"""OSL way, export side: OSL Script nodes presented as MaterialX nodes.

The MaterialX serializer (legacy/graph_request.py) reads a node graph through a
small interface: node.get("materialx_*"), node.inputs / outputs, socket.mtlx_type,
socket.links ... The wrappers below provide it for ShaderNodeScript nodes made by
the OSL way, so export, bake and USD writing share one request format.

Script sockets only know Blender types. The MaterialX type of every socket comes
from the NodeDef (state._MTLX_NODE_DEFS); the socket layout (vector2 -> vector,
color4 -> color + <name>_a, vector4 -> vector + <name>_w, matrix rows) is stored on
the node as 'mtlx_layout' when the node is generated.
"""
import json

from ..common import state

_LAYOUT_CACHE = {}


def is_osl_node(node):
    try:
        return (
            node.bl_idname in ("MTLX_OSL_Node", "ShaderNodeScript")
            and "mtlx_node_def" in node
        )
    except (AttributeError, TypeError, ReferenceError):
        return False


def nodedef_of(node):
    name = node.get("mtlx_node_def", "")
    definition = state._MTLX_NODE_DEFS.get(name)
    if definition is None:
        raise RuntimeError(
            "NodeDef '%s' of node '%s' is not in the MaterialX library "
            "(Library setting changed? Press Reload MaterialX Library)" % (
                name, node.name))
    return definition


def layout_of(node):
    """{'in': {nodedef input: [socket identifiers]}, 'out': {output: [identifiers]}}."""
    raw = node.get("mtlx_layout")
    if raw:
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            pass
    name = node.get("mtlx_node_def", "")
    layout = _LAYOUT_CACHE.get(name)
    if layout is None:
        from .families import get_lib
        from .make import make_osl
        params = make_osl(get_lib(), name)[3]
        layout = {"in": dict(params.inmap), "out": dict(params.outmap)}
        _LAYOUT_CACHE[name] = layout
    return layout


def clear_layout_cache():
    _LAYOUT_CACHE.clear()


def _follow(link):
    """Skip reroutes; None for a muted or dangling link."""
    guard = 0
    while link is not None and guard < 64:
        if getattr(link, "is_muted", False):
            return None
        if link.from_node.bl_idname != "NodeReroute":
            return link
        sockets = link.from_node.inputs
        if not len(sockets) or not sockets[0].links:
            return None
        link = sockets[0].links[0]
        guard += 1
    return None


def osl_output_info(socket):
    """(MaterialX output name, MaterialX type) of a real Script output socket, else None."""
    node = getattr(socket, "node", None)
    if node is None or not is_osl_node(node):
        return None
    definition = nodedef_of(node)
    outmap = layout_of(node)["out"]
    for output in definition["outputs"]:
        names = outmap.get(output["name"], [])
        if names and socket.identifier == names[0]:
            return output["name"], output["type"]
        if socket.identifier in names[1:]:
            raise RuntimeError(
                "%s: only the main output '%s' can be used for MaterialX "
                "(alpha / w / row outputs have no MaterialX equivalent)" % (
                    node.name, output["name"]))
    outputs = definition["outputs"]
    if len(outputs) == 1:
        return outputs[0]["name"], outputs[0]["type"]
    raise RuntimeError("%s: output '%s' not found in NodeDef %s" % (
        node.name, socket.name, definition["name"]))


class OslLink:
    def __init__(self, from_node, from_socket):
        self.from_node = from_node
        self.from_socket = from_socket


class OslOutput:
    is_output = True

    def __init__(self, node, name, mtlx_type):
        self.node = node
        self.name = name
        self.identifier = name
        self.mtlx_type = mtlx_type
        self.is_linked = False
        self.links = []


class OslInput:
    is_output = False

    def __init__(self, node, definition, idents):
        self.node = node
        self.name = definition["name"]
        self.identifier = definition["name"]
        self.mtlx_type = definition["type"]
        self._definition = definition
        self._idents = idents

    def _socket(self, index=0):
        if index >= len(self._idents):
            return None
        wanted = self._idents[index]
        target = self.node.real
        if self.mtlx_type in ("string", "filename") and getattr(target, "bl_idname", "") == "MTLX_OSL_Node":
            from .nodes import _inner_script
            target = _inner_script(target)
            if target is None:
                return None
        for socket in target.inputs:
            if socket.identifier == wanted:
                return socket
        return None

    @property
    def links(self):
        socket = self._socket()
        if socket is None or self.mtlx_type in ("matrix33", "matrix44"):
            return []
        found = []
        for link in socket.links:
            link = _follow(link)
            if link is None:
                continue
            found.append(OslLink(wrap_node(link.from_node),
                                 wrap_socket(link.from_socket)))
        return found

    @property
    def is_linked(self):
        return bool(self.links)

    @property
    def string_value(self):
        if self.mtlx_type in ("string", "filename"):
            return self.mtlx_value_string()
        return ""

    def _numbers(self, count, extra_index=None, extra_default=0.0):
        socket = self._socket()
        values = []
        if socket is not None:
            try:
                values = [float(item) for item in socket.default_value]
            except TypeError:
                values = [float(socket.default_value)]
        values = values[:count]
        if extra_index is not None:
            extra = self._socket(extra_index)
            value = float(extra.default_value) if extra is not None else extra_default
            values = values[:count - 1] + [value]
        while len(values) < count:
            values.append(0.0)
        return values

    def mtlx_value_string(self):
        kind = self.mtlx_type
        socket = self._socket()
        if kind in ("string", "filename"):
            return str(socket.default_value) if socket is not None else \
                str(self._definition.get("value", ""))
        if socket is None and kind not in ("matrix33", "matrix44"):
            return str(self._definition.get("value", "0"))
        if kind == "boolean":
            return "true" if int(round(socket.default_value)) else "false"
        if kind == "integer":
            return str(int(round(socket.default_value)))
        if kind in ("float", "angle"):
            return repr(float(socket.default_value))
        if kind == "matrix33" or kind == "matrix44":
            size = 3 if kind == "matrix33" else 4
            numbers = []
            for row in range(size):
                numbers.extend(self._row(row, size))
            return ", ".join(repr(value) for value in numbers)
        if kind == "color3":
            numbers = self._numbers(3)
        elif kind == "color4":
            numbers = self._numbers(4, 1, 1.0)
        elif kind == "vector2":
            numbers = self._numbers(2)
        elif kind == "vector3":
            numbers = self._numbers(3)
        elif kind == "vector4":
            numbers = self._numbers(4, 1, 0.0)
        else:
            return str(socket.default_value)
        return ", ".join(repr(float(value)) for value in numbers)

    def _row(self, row, size):
        stride = 1 if size == 3 else 2
        socket = self._socket(row * stride)
        values = [float(v) for v in socket.default_value][:3] if socket else [0.0] * 3
        if size == 4:
            extra = self._socket(row * stride + 1)
            values.append(float(extra.default_value) if extra is not None else 0.0)
        return values


class _Sockets:
    def __init__(self, items):
        self._items = list(items)

    def get(self, name, default=None):
        for item in self._items:
            if item.name == name:
                return item
        return default

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._items[key]
        item = self.get(key)
        if item is None:
            raise KeyError(key)
        return item

    def __iter__(self):
        return iter(self._items)

    def __len__(self):
        return len(self._items)


class OslNode:
    """MaterialX view of one OSL Script node."""
    bl_idname = "MTLX_OSL_SCRIPT"

    def __init__(self, real):
        self.real = real
        self.name = real.name
        self.id_data = real.id_data
        self.location = real.location
        definition = nodedef_of(real)
        self._definition = definition
        inmap = layout_of(real)["in"]
        self.inputs = _Sockets(
            OslInput(self, item, inmap.get(item["name"], []))
            for item in definition["inputs"])
        self.outputs = _Sockets(
            OslOutput(self, item["name"], item["type"])
            for item in definition["outputs"])

    def get(self, key, default=None):
        definition = self._definition
        if key == "materialx_node_def":
            return definition["name"]
        if key == "materialx_category":
            return definition["category"]
        if key == "materialx_type":
            return definition["type"]
        if key == "materialx_inputs":
            return json.dumps(definition["inputs"])
        if key == "materialx_outputs":
            return json.dumps(definition["outputs"])
        return default

    def __eq__(self, other):
        return (isinstance(other, OslNode) and other.name == self.name
                and other.id_data == self.id_data)

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash(self.name)


def wrap_node(node):
    """OSL Script nodes get the MaterialX view; every other node stays as it is."""
    if isinstance(node, OslNode):
        return node
    return OslNode(node) if is_osl_node(node) else node


def wrap_socket(socket):
    node = getattr(socket, "node", None)
    if node is None or not is_osl_node(node):
        return socket
    name, kind = osl_output_info(socket)
    return OslOutput(wrap_node(node), name, kind)


def _principled_target():
    try:
        import bpy
        settings = getattr(getattr(bpy.context, "scene", None), "usdbake", None)
        if settings is not None:
            return getattr(settings, "principled_target", "STANDARD") or "STANDARD"
    except Exception:
        pass
    return "STANDARD"


def _principled_transmission_uses_color():
    try:
        import bpy
        settings = getattr(getattr(bpy.context, "scene", None), "usdbake", None)
        if settings is not None:
            return bool(getattr(settings, "transmission_uses_color", True))
    except Exception:
        pass
    return True


def _has_active_link(socket):
    if socket is None:
        return False
    for raw in getattr(socket, "links", ()):
        if _follow(raw) is not None:
            return True
    return False


def _find_surface_definition(category):
    from ..legacy.socketmap import PRINCIPLED_SOCKET_MAP
    prefix = (
        "ND_open_pbr_surface_surfaceshader"
        if category == "open_pbr_surface"
        else "ND_standard_surface_surfaceshader"
    )
    if prefix in state._MTLX_NODE_DEFS:
        return state._MTLX_NODE_DEFS[prefix]
    candidates = sorted(
        k for k in state._MTLX_NODE_DEFS
        if k.startswith(prefix + "_") and k[len(prefix) + 1:].isdigit()
    )
    if candidates:
        return state._MTLX_NODE_DEFS[candidates[-1]]
    mapping = PRINCIPLED_SOCKET_MAP.get(category, {})
    return {
        "name": prefix,
        "category": category,
        "type": "surfaceshader",
        "inputs": [{"name": k, "type": "color3" if "color" in k else "float"} for k in mapping],
        "outputs": [{"name": "out", "type": "surfaceshader"}],
    }


class PrincipledFixedInput:
    is_output = False

    def __init__(self, node, name, mtlx_type, value):
        self.node = node
        self.name = name
        self.identifier = name
        self.mtlx_type = mtlx_type
        self._value = value
        self.links = []
        self.is_linked = False
        self.string_value = value if mtlx_type in ("string", "filename") else ""

    def mtlx_value_string(self):
        return str(self._value)


class PrincipledInput:
    is_output = False

    def __init__(self, node, definition, blender_socket):
        self.node = node
        self.name = definition["name"]
        self.identifier = definition["name"]
        self.mtlx_type = definition["type"]
        self._definition = definition
        self._socket = blender_socket

    @property
    def links(self):
        if self._socket is None:
            return []
        found = []
        for raw in getattr(self._socket, "links", ()):
            link = _follow(raw)
            if link is None:
                continue
            found.append(OslLink(wrap_node(link.from_node),
                                 wrap_socket(link.from_socket)))
        return found

    @property
    def is_linked(self):
        return bool(self.links)

    @property
    def string_value(self):
        if self.mtlx_type in ("string", "filename"):
            return self.mtlx_value_string()
        return ""

    def mtlx_value_string(self):
        socket = self._socket
        kind = self.mtlx_type
        if socket is None or not hasattr(socket, "default_value"):
            return str(self._definition.get("value", "0"))
        val = socket.default_value
        if kind == "boolean":
            return "true" if bool(val) else "false"
        if kind == "integer":
            return str(int(round(float(val))))
        if kind in ("float", "angle"):
            try:
                return repr(float(val))
            except TypeError:
                return repr(float(val[0]))
        if kind in ("color3", "vector2", "vector3", "color4", "vector4"):
            size = {"vector2": 2, "color3": 3, "vector3": 3, "color4": 4, "vector4": 4}[kind]
            try:
                nums = [float(v) for v in val]
            except TypeError:
                nums = [float(val)] * size
            if len(nums) < size:
                if len(nums) == 1:
                    nums = [nums[0]] * size
                else:
                    nums = (nums + [1.0 if kind == "color4" else 0.0] * size)[:size]
            return ", ".join(repr(v) for v in nums[:size])
        return str(val)


class PrincipledSurfaceNode:
    """MaterialX view of Blender's ShaderNodeBsdfPrincipled (Standard Surface or OpenPBR)."""
    bl_idname = "MTLX_PRINCIPLED_SURFACE"

    def __init__(self, real, target=None):
        from ..legacy.socketmap import PRINCIPLED_SOCKET_MAP
        self.real = real
        self.name = real.name
        self.id_data = real.id_data
        self.location = real.location
        resolved_target = target or _principled_target()
        category = "open_pbr_surface" if resolved_target == "OPENPBR" else "standard_surface"
        definition = _find_surface_definition(category)
        self._definition = definition
        mapping = PRINCIPLED_SOCKET_MAP.get(category, {})
        def_by_name = {d["name"]: d for d in definition["inputs"]}

        inputs = []
        handled = set()

        # Full base weight (1.0) matches Principled BSDF's diffuse weight
        base_weight_name = "base_weight" if category == "open_pbr_surface" else "base"
        if base_weight_name in def_by_name and base_weight_name not in mapping:
            inputs.append(PrincipledFixedInput(self, base_weight_name, "float", "1.0"))
            handled.add(base_weight_name)

        subsurface_sock = real.inputs.get("Subsurface Weight")
        subsurface_active = (
            subsurface_sock is not None
            and (_has_active_link(subsurface_sock)
                 or float(getattr(subsurface_sock, "default_value", 0.0)) > 0.0))

        transmission_sock = real.inputs.get("Transmission Weight")
        transmission_active = (
            transmission_sock is not None
            and (_has_active_link(transmission_sock)
                 or float(getattr(transmission_sock, "default_value", 0.0)) > 0.0))

        for mtlx_name, blender_names in mapping.items():
            defn = def_by_name.get(mtlx_name)
            if defn is None:
                continue
            bsock = None
            for bname in blender_names:
                bsock = real.inputs.get(bname)
                if bsock is not None:
                    break
            if bsock is None and mtlx_name == "subsurface_color" and subsurface_active:
                bsock = real.inputs.get("Base Color")
            if bsock is None:
                continue
            # Never emit unlinked default (0,0,0) for defaultgeomprop inputs (normal, tangent, coat_normal)
            if defn.get("defaultgeomprop") and not _has_active_link(bsock):
                continue
            inputs.append(PrincipledInput(self, defn, bsock))
            handled.add(mtlx_name)

        if (
            "transmission_color" in def_by_name
            and "transmission_color" not in handled
            and transmission_active
            and _principled_transmission_uses_color()
        ):
            base_sock = real.inputs.get("Base Color")
            if base_sock is not None:
                inputs.append(PrincipledInput(self, def_by_name["transmission_color"], base_sock))
                handled.add("transmission_color")

        self.inputs = _Sockets(inputs)
        self.outputs = _Sockets(
            OslOutput(self, item["name"], item["type"])
            for item in definition["outputs"])

    def get(self, key, default=None):
        definition = self._definition
        if key == "materialx_node_def":
            return definition["name"]
        if key == "materialx_category":
            return definition["category"]
        if key == "materialx_type":
            return definition["type"]
        if key == "materialx_inputs":
            return json.dumps(definition["inputs"])
        if key == "materialx_outputs":
            return json.dumps(definition["outputs"])
        return default

    def __eq__(self, other):
        return (isinstance(other, PrincipledSurfaceNode) and other.name == self.name
                and other.id_data == self.id_data)

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash(("principled_surface", self.name))


class PrincipledDisplacementNode:
    """MaterialX view of Blender's ShaderNodeDisplacement."""
    bl_idname = "MTLX_PRINCIPLED_DISPLACEMENT"

    def __init__(self, real):
        self.real = real
        self.name = real.name
        self.id_data = real.id_data
        self.location = real.location
        definition = state._MTLX_NODE_DEFS.get("ND_displacement_float") or {
            "name": "ND_displacement_float",
            "category": "displacement",
            "type": "displacementshader",
            "inputs": [
                {"name": "displacement", "type": "float", "value": "0.0"},
                {"name": "scale", "type": "float", "value": "1.0"},
            ],
            "outputs": [{"name": "out", "type": "displacementshader"}],
        }
        self._definition = definition
        def_by_name = {d["name"]: d for d in definition["inputs"]}
        inputs = []
        if "displacement" in def_by_name and real.inputs.get("Height") is not None:
            inputs.append(PrincipledInput(self, def_by_name["displacement"], real.inputs["Height"]))
        if "scale" in def_by_name and real.inputs.get("Scale") is not None:
            inputs.append(PrincipledInput(self, def_by_name["scale"], real.inputs["Scale"]))
        self.inputs = _Sockets(inputs)
        self.outputs = _Sockets(
            OslOutput(self, item["name"], item["type"])
            for item in definition["outputs"])

    def get(self, key, default=None):
        definition = self._definition
        if key == "materialx_node_def":
            return definition["name"]
        if key == "materialx_category":
            return definition["category"]
        if key == "materialx_type":
            return definition["type"]
        if key == "materialx_inputs":
            return json.dumps(definition["inputs"])
        if key == "materialx_outputs":
            return json.dumps(definition["outputs"])
        return default

    def __eq__(self, other):
        return (isinstance(other, PrincipledDisplacementNode) and other.name == self.name
                and other.id_data == self.id_data)

    def __ne__(self, other):
        return not self.__eq__(other)

    def __hash__(self):
        return hash(("principled_displacement", self.name))


# ---------------------------------------------------------------------------
# roots (Material Output -> Script shader / Principled BSDF), same contract as legacy/roots.py
# ---------------------------------------------------------------------------

def _type_of(node):
    try:
        return nodedef_of(node)["type"]
    except RuntimeError:
        return ""


def _is_principled_node(node):
    return getattr(node, "bl_idname", "") == "ShaderNodeBsdfPrincipled"


def _is_displacement_node(node):
    return getattr(node, "bl_idname", "") == "ShaderNodeDisplacement"


def principled_surface_roots(material):
    if not material.use_nodes or material.node_tree is None:
        return []
    return [PrincipledSurfaceNode(node) for node in material.node_tree.nodes
            if _is_principled_node(node)]


def selected_principled_root(material):
    roots = principled_surface_roots(material)
    if not roots:
        return None
    outputs = _material_outputs(material)
    if outputs:
        source = _linked_source(outputs[0], "Surface")
        if source is not None and _is_principled_node(source):
            return PrincipledSurfaceNode(source)
    if len(roots) == 1:
        return roots[0]
    raise RuntimeError(
        "%s has multiple Principled BSDF nodes; connect one to Material Output.Surface"
        % material.name)


def selected_principled_displacement_root(material):
    outputs = _material_outputs(material)
    if not outputs:
        return None
    source = _linked_source(outputs[0], "Displacement")
    if source is not None and _is_displacement_node(source):
        return PrincipledDisplacementNode(source)
    return None


def surface_roots(material):
    if not material.use_nodes or material.node_tree is None:
        return []
    osl_roots = [wrap_node(node) for node in material.node_tree.nodes
                 if is_osl_node(node) and _type_of(node) == "surfaceshader"]
    if osl_roots:
        return osl_roots
    return principled_surface_roots(material)


def _material_outputs(material):
    outputs = [node for node in material.node_tree.nodes
               if node.bl_idname == "ShaderNodeOutputMaterial"
               and getattr(node, "target", "ALL") in ("ALL", "CYCLES")]
    active = [node for node in outputs if getattr(node, "is_active_output", True)]
    return active or outputs


def _linked_source(output, socket_name):
    socket = output.inputs.get(socket_name)
    if socket is None:
        return None
    links = [item for item in (_follow(link) for link in socket.links) if item]
    if len(links) > 1:
        raise RuntimeError("Material Output.%s must have one connection" % socket_name)
    return links[0].from_node if links else None


def selected_surface_root(material):
    osl_roots = [wrap_node(node) for node in material.node_tree.nodes
                 if is_osl_node(node) and _type_of(node) == "surfaceshader"] if (
        material.use_nodes and material.node_tree is not None) else []
    outputs = _material_outputs(material) if (material.use_nodes and material.node_tree is not None) else []
    if outputs:
        source = _linked_source(outputs[0], "Surface")
        if source is not None:
            if is_osl_node(source) and _type_of(source) == "surfaceshader":
                return wrap_node(source)
            if _is_principled_node(source):
                return PrincipledSurfaceNode(source)
            raise RuntimeError(
                "%s: Material Output.Surface must connect to a MaterialX "
                "surface node (OpenPBR / Standard Surface) or Principled BSDF"
                % material.name)
    if len(osl_roots) == 1:
        return osl_roots[0]
    if osl_roots:
        raise RuntimeError(
            "%s has multiple MaterialX surfaces; connect the one to export to "
            "Material Output.Surface" % material.name)
    return selected_principled_root(material)


def selected_displacement_root(material):
    outputs = _material_outputs(material) if (material.use_nodes and material.node_tree is not None) else []
    if not outputs:
        return None
    source = _linked_source(outputs[0], "Displacement")
    if source is None:
        return None
    if is_osl_node(source):
        if _type_of(source) != "displacementshader":
            raise RuntimeError(
                "%s: Material Output.Displacement must connect directly to a "
                "MaterialX displacement shader" % material.name)
        return wrap_node(source)
    if _is_displacement_node(source):
        return PrincipledDisplacementNode(source)
    return None

