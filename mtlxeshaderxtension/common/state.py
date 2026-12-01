"""common/state"""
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


_MTLX_NODE_CLASSES = []


_MTLX_NODE_ITEMS = []


_MTLX_MENU_CLASSES = []


_MTLX_GROUP_ITEMS = []


_MTLX_NODE_DEFS = {}


_MTLX_CONVERT_NODE_DEFS = {}


_MTLX_BAKE_RUNNING = False


_MTLX_RANGE_CLAMPING = set()


_MTLX_CONVERT_MODE = "API"


_MTLX_ALL_NODEDEF_NAMES = set()  # every nodedef name in the libraries


_MTLX_UV_INPUT_NAMES = ("texcoord", "st", "uv", "uvs", "coord", "coords")


# full add-on package name (also for extensions): "<pkg>.common.state" -> "<pkg>"
_MTLX_ADDON_ID = __name__.rsplit(".", 2)[0]

# Node system: "OSL" (Live OSL: MaterialX nodes as OSL Script nodes rendered
# directly by Cycles) or "NO_OSL" (custom MaterialX nodes translated and baked
# to Principled). Mirrors Scene.usdbake.node_mode.
NODE_MODE = "OSL"
