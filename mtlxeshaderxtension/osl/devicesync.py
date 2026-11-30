"""osl/devicesync - keep the subsurface method of the OSL nodes in step with the render device.

'Full BSSRDF on CPU, off on GPU' must follow the device the render really uses. The OSL text is static, so it
is rewritten (and recompiled) as soon as the effective device changes. Three independent triggers, because
no single one is reliable for a property that lives on scene.cycles:
  * depsgraph_update_post  - fires right after Device is changed, before the viewport renders again
  * a 0.25 s polling timer - catches changes that do not tag the depsgraph (Preferences > GPU backend)
  * render_pre / load_post / msgbus - final render start, file open, RNA notification
All of them only compare the cached effective method; the rewrite runs when it differs from the nodes.
"""
import bpy

from .families import _osl_trees
from .nodes import _rewrite_osl_nodes, gpu_safe_for
from .params import _sss_name

_OWNER = object()
_STATE = {"last": None, "busy": False}


class _Ctx:
    def __init__(self, scene):
        self.scene = scene


def _stale(want):
    for tree in _osl_trees():
        for node in tree.nodes:
            if "mtlx_node_def" in node and node.get("mtlx_subsurface", "none") != want:
                return True
    return False


def check(scene=None, force=False):
    """Rewrite the OSL nodes if CPU_ONLY now needs another method than they were written with."""
    if _STATE["busy"]:
        return
    scene = scene or getattr(bpy.context, "scene", None)
    props = getattr(scene, "mtlx_osl_props", None) if scene is not None else None
    if props is None or props.subsurface_mode != "CPU_ONLY":
        _STATE["last"] = None
        return
    style = gpu_safe_for(_Ctx(scene))
    if style == _STATE["last"] and not force:
        return
    _STATE["busy"] = True
    try:
        if _stale(_sss_name(style)):
            _rewrite_osl_nodes(style, context=bpy.context)
        _STATE["last"] = style
    except Exception as error:  # never break the viewport / a render over this
        print("MaterialX subsurface device sync failed:", error)
    finally:
        _STATE["busy"] = False


def _depsgraph_post(scene, _depsgraph=None):
    check(scene)


def _render_pre(scene, *_args):
    check(scene, force=True)


def _load_post(*_args):
    _STATE["last"] = None
    subscribe()
    check(force=True)


def _poll():
    check()
    return 0.25


def request_sync(*_args):
    check()


def subscribe(*_args):
    try:
        bpy.msgbus.clear_by_owner(_OWNER)
    except Exception:
        pass
    keys = [(bpy.types.CyclesRenderSettings, "device")]
    if hasattr(bpy.types, "CyclesPreferences"):
        keys.append((bpy.types.CyclesPreferences, "compute_device_type"))
    for key in keys:
        try:
            bpy.msgbus.subscribe_rna(key=key, owner=_OWNER, args=(), notify=request_sync)
        except (TypeError, ValueError, RuntimeError):
            pass


_HANDLERS = (
    ("depsgraph_update_post", _depsgraph_post),
    ("render_pre", _render_pre),
    ("load_post", _load_post),
)


def register():
    subscribe()
    for name, fn in _HANDLERS:
        handlers = getattr(bpy.app.handlers, name)
        if fn not in handlers:
            handlers.append(fn)
    if not bpy.app.timers.is_registered(_poll):
        bpy.app.timers.register(_poll, first_interval=1.0, persistent=True)


def unregister():
    try:
        bpy.msgbus.clear_by_owner(_OWNER)
    except Exception:
        pass
    for name, fn in _HANDLERS:
        handlers = getattr(bpy.app.handlers, name)
        if fn in handlers:
            handlers.remove(fn)
    if bpy.app.timers.is_registered(_poll):
        bpy.app.timers.unregister(_poll)
