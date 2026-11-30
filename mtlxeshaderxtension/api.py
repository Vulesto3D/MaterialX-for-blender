"""What export/ and importer/ call (they were written against the old __main__.py).

Mode aware: with the new (OSL) way, roots come from Material Output + OSL Script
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
from .legacy import roots as _legacy_roots
from .legacy.bake_worker import GRAPH_BAKE_WORKER_SRC
from .legacy.convert import _mtlx_node_class_id
from .legacy.graph_request import _mtlx_graph_request
from .legacy.nodedefs import _mtlx_register_node_defs
from .legacy.nodes import _mtlx_set_socket_value
from .legacy.operators import _mtlx_find_node_def, _mtlx_new_material_scaffold
from .legacy.roots import _mtlx_find_active_material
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
    roots = _legacy_roots._mtlx_surface_roots(material)
    if roots:
        return roots
    return _osl_graph.principled_surface_roots(material)


def _mtlx_selected_surface_root(material):
    if is_osl():
        return _osl_graph.selected_surface_root(material)
    root = _legacy_roots._mtlx_selected_surface_root(material)
    if root is not None:
        return root
    return _osl_graph.selected_principled_root(material)


def _mtlx_selected_displacement_root(material):
    if is_osl():
        return _osl_graph.selected_displacement_root(material)
    root = _legacy_roots._mtlx_selected_displacement_root(material)
    if root is not None:
        return root
    return _osl_graph.selected_principled_displacement_root(material)
