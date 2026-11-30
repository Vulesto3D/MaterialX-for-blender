"""legacy/graphhelp"""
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


def _manifest_value(value, value_type, socket):
    if value_type == "boolean":
        return str(value).strip().lower() in ("true", "1")
    values = [float(part) for part in str(value).replace(",", " ").split()]
    if not values:
        raise ValueError("MaterialX input has no numeric value")
    try:
        size = len(socket.default_value)
    except TypeError:
        return values[0]
    if len(values) == 1:
        values *= size
    elif len(values) < size:
        values += [1.0] * (size - len(values))
    return tuple(values[:size])


_MTLX_MATH_OPERATIONS = {
    "add": "ADD",
    "subtract": "SUBTRACT",
    "multiply": "MULTIPLY",
    "divide": "DIVIDE",
    "power": "POWER",
    "absval": "ABSOLUTE",
    "floor": "FLOOR",
    "ceil": "CEIL",
    "min": "MINIMUM",
    "max": "MAXIMUM",
    "sin": "SINE",
    "cos": "COSINE",
    "tan": "TANGENT",
    "sqrt": "SQRT",
    "exp": "EXPONENT",
    "ln": "LOGARITHM",
    "modulo": "FLOORED_MODULO",
    "round": "ROUND",
    "sign": "SIGN",
}


def _mtlx_graph_input(node_data, name):
    inputs = node_data.get("inputs", {})
    if isinstance(inputs, dict):
        return inputs.get(name, {})
    return next(
        (item for item in inputs if item.get("name") == name), {})


def _mtlx_graph_literal(node_data, input_name, graph_nodes):
    input_data = _mtlx_graph_input(node_data, input_name)
    connection = input_data.get("connection")
    if connection:
        source_data = graph_nodes.get(connection.get("node"), {})
        if _mtlx_graph_is_constant(source_data):
            return _mtlx_graph_literal(source_data, "value", graph_nodes)
        return None
    return input_data.get("value")


def _mtlx_graph_is_constant(node_data):
    category = node_data.get("category", "")
    return (
        category in ("constant", "constant_float", "constant_color3",
                     "constant_color4")
        or node_data.get("node_def", "").startswith("ND_constant_")
    )


def _mtlx_graph_constant_value(connection, graph_nodes):
    source_data = graph_nodes.get(connection.get("node"), {})
    if not _mtlx_graph_is_constant(source_data):
        return None
    return _mtlx_graph_literal(source_data, "value", graph_nodes)
