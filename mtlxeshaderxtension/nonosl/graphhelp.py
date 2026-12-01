"""nonosl/graphhelp"""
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
