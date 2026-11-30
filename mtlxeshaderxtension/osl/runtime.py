"""OSL way: the parts that are registered at run time (node properties, menus, handlers)."""
import bpy

from . import prelude, slots, state
from .families import _FAMILIES, _variant_items, build_families, clear_caches as _clear_family_caches, get_lib, node_items
from .menus import _make_group_menu, _menu_entries
from .mtlxgraph import clear_layout_cache
from .mtlxlib import write_log
from .nodes import MTLX_OSL_Node, _rewrite_osl_nodes, gpu_safe_for
from .slots import MAX_ENUM, _slot_items, _slot_update, _sync_enum_labels

_RUNTIME = bpy.app.driver_namespace


def _osl_node_types():
    types = [bpy.types.ShaderNodeScript]
    if hasattr(bpy.types, "MTLX_OSL_Node"):
        types.append(bpy.types.MTLX_OSL_Node)
    if MTLX_OSL_Node not in types:
        types.append(MTLX_OSL_Node)
    return types


def _drop_group_menus():
    for cls in _RUNTIME.pop("mtlx_osl_menu_classes", []):
        try:
            bpy.utils.unregister_class(cls)
        except Exception:
            pass
    _RUNTIME.pop("mtlx_osl_group_ids", None)


def build_group_menus():
    _drop_group_menus()
    menus, group_ids = [], []
    for i, (title, entries) in enumerate(_menu_entries().items()):
        cls = _make_group_menu(i, title, entries)
        bpy.utils.register_class(cls)
        menus.append(cls)
        group_ids.append((cls.bl_idname, title))
    _RUNTIME["mtlx_osl_menu_classes"] = menus
    _RUNTIME["mtlx_osl_group_ids"] = group_ids
    return len(menus)


def register_dynamic():
    unregister_dynamic()
    state._ITEMS.clear()
    state._LIB = None
    _clear_family_caches()
    slots.clear_caches()
    prelude.clear_caches()
    for cls in _osl_node_types():
        cls.mtlx_variant = bpy.props.EnumProperty(
            name="Variant", description="Variant of this OSL node: value type or 2D/3D",
            items=_variant_items)
        for i in range(MAX_ENUM):
            setattr(cls, f"mtlx_e{i}", bpy.props.EnumProperty(
                name=f"Option {i + 1}", items=_slot_items(i), update=_slot_update(i)))
    count = build_group_menus()
    if _sync_enum_labels not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_sync_enum_labels)
    write_log([f"register OK: {len(get_lib().nd)} nodedefs, {len(_FAMILIES)} families, "
               f"{count} menu groups"], sync_blend=False)


def unregister_dynamic():
    _drop_group_menus()
    for handler in list(bpy.app.handlers.depsgraph_update_post):
        if getattr(handler, "__name__", "") == "_sync_enum_labels":
            bpy.app.handlers.depsgraph_update_post.remove(handler)
    for cls in _osl_node_types():
        for attr in ["mtlx_variant"] + [f"mtlx_e{i}" for i in range(MAX_ENUM)]:
            if hasattr(cls, attr):
                try:
                    delattr(cls, attr)
                except Exception:
                    pass
    state._ITEMS.clear()
    state._LIB = None
    _clear_family_caches()
    slots.clear_caches()
    prelude.clear_caches()


def reload_osl(context=None, refresh_nodes=True):
    """Library setting changed or Reload pressed: re-index the library, rebuild menus, and refresh nodes."""
    state._ITEMS.clear()
    state._LIB = None
    clear_layout_cache()
    _clear_family_caches()
    slots.clear_caches()
    prelude.clear_caches()
    lib = get_lib()
    node_items(None, None)
    groups = build_group_menus()
    if refresh_nodes:
        ctx = context or getattr(bpy, "context", None)
        gpu = gpu_safe_for(ctx) if ctx is not None and getattr(ctx, "scene", None) is not None else "none"
        _rewrite_osl_nodes(gpu, update_sockets=True, context=ctx)
    return len(lib.nd), groups
