"""OSL way, Convert Nodes = User (manual+help): convert nodes on mismatched links.

Viewport rendering does not need them (Blender converts float / color / vector
sockets itself); the MaterialX export does, so the helper puts ND_convert nodes
into the user's tree when asked (button in the Shader Editor panel).
"""
from datetime import datetime

from ..common import state
from .materials import make_script_node
from .mtlxgraph import is_osl_node, layout_of, nodedef_of, osl_output_info
from .mtlxlib import write_log


def _destination_type(socket):
    node = socket.node
    if not is_osl_node(node):
        return ""
    try:
        for item in nodedef_of(node)["inputs"]:
            idents = layout_of(node)["in"].get(item["name"]) or []
            if idents and idents[0] == socket.identifier:
                return item["type"]
    except RuntimeError:
        return ""
    return ""


def insert_convert_nodes(context, tree):
    log = [f"\n--- {datetime.now():%H:%M:%S} | insert convert nodes ---"]
    inserted = 0
    for link in list(tree.links):
        if getattr(link, "is_muted", False):
            continue
        src, dst = link.from_socket, link.to_socket
        if is_osl_node(src.node):
            try:
                info = osl_output_info(src)
            except RuntimeError:
                continue
            src_type = info[1] if info is not None else ""
        else:
            try:
                from ..legacy.serialize import _mtlx_output_type
                src_type = _mtlx_output_type(src)
            except RuntimeError:
                continue
        to_type = _destination_type(dst)
        if not src_type or not to_type or src_type == to_type:
            continue
        definition = state._MTLX_CONVERT_NODE_DEFS.get((src_type, to_type))
        if definition is None:
            log.append("no direct convert %s -> %s for %s" % (src_type, to_type, dst.name))
            continue
        location = ((src.node.location.x + dst.node.location.x) / 2.0,
                    (src.node.location.y + dst.node.location.y) / 2.0)
        convert = make_script_node(context, tree, definition["name"], location, log)
        in_socket = next((s for s in convert.inputs), None)
        out_socket = convert.outputs[0] if len(convert.outputs) else None
        if in_socket is None or out_socket is None:
            tree.nodes.remove(convert)
            continue
        tree.links.remove(link)
        tree.links.new(src, in_socket)
        tree.links.new(out_socket, dst)
        inserted += 1
    write_log(log, sync_blend=False)
    return inserted
