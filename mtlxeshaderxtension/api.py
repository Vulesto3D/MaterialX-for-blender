"""The add-on's internal API: the one namespace export/ and importer/ call into.

export/export_usd.py and importer/import_usd.py never import the node-system
code (osl/, nonosl/) themselves. common/extensions.py hands them this module on
register() and they reach everything through it (graph request, bake worker
source, library setting, UV helpers, material roots).

Mode aware: with Live OSL, roots come from Material Output + OSL Script
nodes; with No OSL from the MaterialX Output node. The graph request itself
is shared (OSL nodes are presented to it through osl/mtlxgraph.py).
"""
from .common import state
from .common.library import _mtlx_library_setting
from .common.mode import is_osl
from .common.paths import _mtlx_prefs, _mtlx_temp_dir, find_python
from .common.request import (
    _mtlx_geomprop_uv_to_texcoord, _mtlx_split_attribute_inputs,
    _mtlx_update_request_texcoord_index, _mtlx_uv_export_names)
from .common.uv import (
    _mtlx_create_missing_uv, _mtlx_ensure_uv_layer,
    _mtlx_request_uv_name, _mtlx_resolve_uv_name)
from .nonosl import roots as _nonosl_roots
from .nonosl.bake_worker import GRAPH_BAKE_WORKER_SRC
from .nonosl.convert import _mtlx_node_class_id
from .nonosl.graph_request import _mtlx_graph_request
from .nonosl.nodedefs import _mtlx_register_node_defs
from .nonosl.nodes import _mtlx_set_socket_value
from .nonosl.operators import _mtlx_find_node_def, _mtlx_new_material_scaffold
from .nonosl.roots import _mtlx_find_active_material
from .osl import mtlxgraph as _osl_graph

__all__ = [
    "GRAPH_BAKE_WORKER_SRC", "find_python", "is_osl",
    "_mtlx_create_missing_uv", "_mtlx_ensure_uv_layer",
    "_mtlx_find_active_material", "_mtlx_find_node_def", "_mtlx_geomprop_uv_to_texcoord",
    "_mtlx_graph_request", "_mtlx_library_setting", "_mtlx_new_material_scaffold",
    "_mtlx_node_class_id", "_mtlx_prefs", "_mtlx_register_node_defs",
    "_mtlx_request_uv_name", "_mtlx_selected_displacement_root",
    "_mtlx_selected_surface_root", "_mtlx_set_socket_value",
    "_mtlx_split_attribute_inputs", "_mtlx_surface_roots", "_mtlx_temp_dir",
    "_mtlx_uv_export_names"]


def __getattr__(name):
    # live state (these dicts are replaced when the library is reloaded)
    if name in ("_MTLX_NODE_DEFS", "_MTLX_ALL_NODEDEF_NAMES"):
        return getattr(state, name)
    raise AttributeError(name)


def _mtlx_surface_roots(material):
    if is_osl():
        return _osl_graph.surface_roots(material)
    roots = _nonosl_roots._mtlx_surface_roots(material)
    if roots:
        return roots
    return _osl_graph.principled_surface_roots(material)


def _mtlx_selected_surface_root(material):
    if is_osl():
        return _osl_graph.selected_surface_root(material)
    root = _nonosl_roots._mtlx_selected_surface_root(material)
    if root is not None:
        return root
    return _osl_graph.selected_principled_root(material)


def _mtlx_selected_displacement_root(material):
    if is_osl():
        return _osl_graph.selected_displacement_root(material)
    root = _nonosl_roots._mtlx_selected_displacement_root(material)
    if root is not None:
        return root
    return _osl_graph.selected_principled_displacement_root(material)
