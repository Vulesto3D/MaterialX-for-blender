"""Which node system is active: new (OSL Script nodes) or old (translate / bake)."""
import bpy

from . import state


def node_mode():
    """'OSL' (Live OSL) or 'LEGACY' (No OSL): the scene setting, else the last known."""
    try:
        value = bpy.context.scene.usdbake.node_mode
    except (AttributeError, RuntimeError):
        value = None
    if value in ("OSL", "LEGACY"):
        state.NODE_MODE = value
    return state.NODE_MODE


def is_osl():
    return node_mode() == "OSL"
