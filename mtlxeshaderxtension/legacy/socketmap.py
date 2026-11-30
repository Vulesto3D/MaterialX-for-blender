"""legacy/socketmap"""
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


# ---------------------------------------------------------------------------
# Blender side
# ---------------------------------------------------------------------------
PRINCIPLED_SOCKET_MAP = {
    "standard_surface": {
        "base_color": ("Base Color",),
        "diffuse_roughness": ("Diffuse Roughness",),
        "metalness": ("Metallic",),
        "specular": ("Specular IOR Level",),
        "specular_color": ("Specular Tint",),
        "specular_roughness": ("Roughness",),
        "specular_IOR": ("IOR",),
        "specular_anisotropy": ("Anisotropic IOR Level", "Anisotropic"),
        "specular_rotation": ("Anisotropic Rotation",),
        "transmission": ("Transmission Weight",),
        "transmission_dispersion": ("Transmission Dispersion Scale",),
        "subsurface": ("Subsurface Weight",),
        "subsurface_color": ("Subsurface Color",),
        "subsurface_radius": ("Subsurface Radius",),
        "subsurface_scale": ("Subsurface Scale",),
        "subsurface_anisotropy": ("Subsurface Anisotropy",),
        "sheen": ("Sheen Weight",),
        "sheen_color": ("Sheen Tint",),
        "sheen_roughness": ("Sheen Roughness",),
        "coat": ("Coat Weight",),
        "coat_color": ("Coat Tint",),
        "coat_roughness": ("Coat Roughness",),
        "coat_anisotropy": ("Coat Anisotropic IOR Level",),
        "coat_rotation": ("Coat Anisotropic Rotation",),
        "coat_IOR": ("Coat IOR",),
        "coat_normal": ("Coat Normal",),
        "thin_film_thickness": ("Thin Film Thickness",),
        "thin_film_IOR": ("Thin Film IOR",),
        "emission": ("Emission Strength",),
        "emission_color": ("Emission Color",),
        "opacity": ("Alpha",),
        "thin_walled": ("Thin Wall",),
        "normal": ("Normal",),
        "tangent": ("Tangent",),
    },
    "open_pbr_surface": {
        "base_color": ("Base Color",),
        "base_diffuse_roughness": ("Diffuse Roughness",),
        "base_metalness": ("Metallic",),
        "specular_weight": ("Specular IOR Level",),
        "specular_color": ("Specular Tint",),
        "specular_roughness": ("Roughness",),
        "specular_ior": ("IOR",),
        "specular_roughness_anisotropy": ("Anisotropic IOR Level", "Anisotropic"),
        "transmission_weight": ("Transmission Weight",),
        "transmission_dispersion_scale": ("Transmission Dispersion Scale",),
        "transmission_dispersion_abbe_number": ("Transmission Dispersion Abbe Number",),
        "subsurface_weight": ("Subsurface Weight",),
        "subsurface_color": ("Subsurface Color",),
        "subsurface_radius": ("Subsurface Scale",),
        "subsurface_radius_scale": ("Subsurface Radius",),
        "subsurface_scatter_anisotropy": ("Subsurface Anisotropy",),
        "fuzz_weight": ("Sheen Weight",),
        "fuzz_color": ("Sheen Tint",),
        "fuzz_roughness": ("Sheen Roughness",),
        "coat_weight": ("Coat Weight",),
        "coat_color": ("Coat Tint",),
        "coat_roughness": ("Coat Roughness",),
        "coat_roughness_anisotropy": ("Coat Anisotropic IOR Level",),
        "coat_ior": ("Coat IOR",),
        "thin_film_weight": ("Thin Film Weight",),
        "thin_film_thickness": ("Thin Film Thickness",),
        "thin_film_ior": ("Thin Film IOR",),
        "emission_luminance": ("Emission Strength",),
        "emission_color": ("Emission Color",),
        "geometry_opacity": ("Alpha",),
        "geometry_thin_walled": ("Thin Wall",),
        "geometry_normal": ("Normal",),
        "geometry_coat_normal": ("Coat Normal",),
        "geometry_tangent": ("Tangent",),
        "geometry_coat_tangent": ("Coat Tangent",),
    },
}
