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


_MTLX_GRAPH_FINGERPRINTS = {}


_MTLX_GRAPH_STATES = {}


_MTLX_AUTO_UPDATE_QUEUE = {}


_MTLX_BAKE_RUNNING = False


_MTLX_AUTO_UPDATE_DEBOUNCE = 0.15


_MTLX_RANGE_CLAMPING = set()


# When True: Blender ColorRamp -> huniformramp + hinvlinear (Houdini-only).
# When False: Blender ColorRamp -> ND_ramp (standard MaterialX, portable, Unreal Engine compatible).
_MTLX_USE_HOUDINI_RAMP = False


_MTLX_CONVERT_MODE = "API"


_MTLX_ALL_NODEDEF_NAMES = set()  # every nodedef name in the libraries


_MTLX_UV_INPUT_NAMES = ("texcoord", "st", "uv", "uvs", "coord", "coords")


# full add-on package name (also for extensions): "<pkg>.common.state" -> "<pkg>"
_MTLX_ADDON_ID = __name__.rsplit(".", 2)[0]

# Node system: "OSL" (new way: MaterialX nodes as OSL Script nodes rendered
# directly by Cycles) or "LEGACY" (old way: custom MaterialX nodes translated
# and baked to Principled). Mirrors Scene.usdbake.node_mode.
NODE_MODE = "OSL"
