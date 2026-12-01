"""Which node system is active: Live OSL (OSL Script nodes) or No OSL (translate / bake)."""
import bpy

from . import state


def node_mode():
    """'OSL' (Live OSL) or 'NO_OSL' (No OSL): the scene setting, else the last known."""
    try:
        value = bpy.context.scene.usdbake.node_mode
    except (AttributeError, RuntimeError):
        value = None
    if value in ("OSL", "NO_OSL"):
        state.NODE_MODE = value
    return state.NODE_MODE


def is_osl():
    return node_mode() == "OSL"
