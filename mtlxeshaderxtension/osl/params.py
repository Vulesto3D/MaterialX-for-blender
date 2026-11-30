"""osl/params"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from .mtlxlib import FALLBACK_INPUT_RANGES, SURFACE_CATEGORIES, _split_nums, _split_py_nums, esc_str, fl


OSL_KW = {
    "color", "vector", "normal", "point", "matrix", "float", "int", "string", "output", "closure", "struct",
    "shader", "surface", "displacement", "volume", "if", "else", "for", "while", "do", "break", "continue",
    "return", "void", "true", "false", "public", "varying", "uniform", "bool", "const", "switch", "case",
    "default", "and", "or", "not", "xor", "u", "v", "P", "N", "Ng", "I", "Ps", "dPdu", "dPdv", "Ci", "time",
    "dtime", "dPdtime", "vector2", "vector4", "color4", "surfaceshader", "displacementshader",
    "volumeshader", "lightshader", "BSDF", "EDF", "VDF",
    "mix", "clamp", "smoothstep", "step", "min", "max", "abs", "sign", "floor", "ceil", "round", "trunc",
    "mod", "fmod", "pow", "sqrt", "inversesqrt", "exp", "exp2", "expm1", "log", "log2", "log10", "logb",
    "sin", "cos", "tan", "asin", "acos", "atan", "atan2", "sinh", "cosh", "tanh", "degrees", "radians",
    "dot", "cross", "length", "distance", "normalize", "hypot", "determinant", "transpose", "transform",
    "transformc", "texture", "texture3d", "environment", "noise", "pnoise", "snoise", "cellnoise", "hashnoise",
    "spline", "luminance", "blackbody", "wavelength_color", "isconnected", "getattribute", "setmessage",
    "getmessage", "substr", "strlen", "concat", "startswith", "endswith", "stoi", "stof", "split", "printf",
    "format", "error", "warning", "debug", "dx", "dy", "Dz", "filterwidth", "area", "calculatenormal",
    "bump", "displace", "transparent", "emission", "absorption", "henyey_greenstein", "isotropic", "diffuse",
    "oren_nayar", "ward", "microfacet", "reflection", "refraction", "translucent", "bssrdf", "background",
    "holdout", "raytype", "backfacing", "surfacearea", "M_PI", "M_E", "M_SQRT2",
}


DEF = {"float": "0.0", "integer": "0", "boolean": "0", "string": '""', "filename": '""',
       "color3": "color(0)", "vector3": "vector(0)"}


PY_DEF = {"float": 0.0, "integer": 0, "boolean": 0, "string": "", "filename": "",
          "color3": (0.0, 0.0, 0.0, 1.0), "vector3": (0.0, 0.0, 0.0)}


SOCK = {"float": "NodeSocketFloat", "int": "NodeSocketInt", "color": "NodeSocketColor", "vector": "NodeSocketVector",
        "string": "NodeSocketString", "closure color": "NodeSocketShader"}


CLOS = ("BSDF", "EDF", "VDF")


PLAIN = ("float", "integer", "boolean", "string", "filename", "color3", "vector3")


def pname(n, used):
    clean = re.sub(r"[^A-Za-z0-9_]", "_", n or "param")
    if not clean or clean[0].isdigit():
        clean = "_" + clean
    p = clean + "_in" if clean in OSL_KW else clean
    while p in used:
        p += "_in"
    return p


def _enum_items(inp):
    """[(int/str value, label)] matching __main__.py _mtlx_enum_items."""
    raw_enum = inp.get("enum")
    if not raw_enum:
        return []
    names = [part.strip() for part in raw_enum.split(",") if part.strip()]
    if inp.get("type") == "integer":
        values = list(range(len(names)))
        raw_vals = inp.get("enumvalues")
        if raw_vals:
            try:
                parsed = [int(float(part)) for part in raw_vals.split(",")]
                if len(parsed) == len(names):
                    values = parsed
            except ValueError:
                pass
        return list(zip(values, names))
    return [(name, name) for name in names]


def _float_range(category, inp):
    t = inp.get("type")
    if t not in ("float", "integer"):
        return None

    def _num(attr):
        raw = inp.get(attr)
        if raw in (None, ""):
            return None
        try:
            vals = _split_py_nums(raw, 1)
            return vals[0] if (vals and math.isfinite(vals[0])) else None
        except Exception:
            return None

    u_lo, u_hi = _num("uimin"), _num("uimax")
    s_lo, s_hi = _num("uisoftmin"), _num("uisoftmax")
    lo_v = u_lo if u_lo is not None else s_lo
    hi_v = u_hi if u_hi is not None else s_hi
    if lo_v is not None and hi_v is not None and lo_v > hi_v:
        if u_lo is not None and u_hi is None:
            hi_v = None
        elif s_lo is not None and s_hi is not None and s_lo <= s_hi:
            lo_v, hi_v = s_lo, s_hi
    if lo_v is not None or hi_v is not None:
        return (lo_v, hi_v)
    if category in SURFACE_CATEGORIES and t == "float":
        rng = FALLBACK_INPUT_RANGES.get((category, inp.get("name")))
        if rng is not None:
            return rng
    if t == "float" and inp.get("name") == "mix":
        return (0.0, 1.0)
    return None


def _clamp_val(val, vrange):
    if vrange is None:
        return val
    lo, hi = vrange
    if lo is not None:
        val = max(val, lo)
    if hi is not None:
        val = min(val, hi)
    return val


def _osl_meta(items):
    return (" [[ " + ", ".join(items) + " ]]") if items else ""


def _build_param_meta(t, inp, category, label_suffix="", force_range=None):
    meta = []
    uiname = inp.get("uiname") or ""
    if uiname:
        lbl = f"{uiname} {label_suffix}".strip() if label_suffix else uiname
        meta.append(f'string label = "{esc_str(lbl)}"')
    if t == "boolean":
        meta.extend(['string widget = "checkBox"', "int min = 0", "int max = 1"])
    elif t == "filename":
        meta.append('string widget = "filename"')
    elif t in ("float", "integer"):
        rng = force_range if force_range is not None else _float_range(category, inp)
        s_lo, s_hi = inp.get("uisoftmin"), inp.get("uisoftmax")
        if t == "float":
            if rng is not None:
                if rng[0] is not None and math.isfinite(rng[0]): meta.append(f"float min = {fl(rng[0])}")
                if rng[1] is not None and math.isfinite(rng[1]): meta.append(f"float max = {fl(rng[1])}")
            if s_lo not in (None, ""):
                sv = _split_py_nums(s_lo, 1)[0]
                if math.isfinite(sv): meta.append(f"float softmin = {fl(sv)}")
            if s_hi not in (None, ""):
                sv = _split_py_nums(s_hi, 1)[0]
                if math.isfinite(sv): meta.append(f"float softmax = {fl(sv)}")
        else:
            enums = _enum_items(inp)
            if enums:
                opts = "|".join(f"{str(nm).replace('|', '/').replace(':', '-')}:{val}" for val, nm in enums)
                meta.append('string widget = "mapper"')
                meta.append(f'string options = "{esc_str(opts)}"')
            elif rng is not None:
                if rng[0] is not None and math.isfinite(rng[0]): meta.append(f"int min = {int(rng[0])}")
                if rng[1] is not None and math.isfinite(rng[1]): meta.append(f"int max = {int(rng[1])}")
    elif t == "string":
        enums = _enum_items(inp)
        if enums:
            opts = "|".join(str(nm).replace("|", "/") for _, nm in enums)
            meta.append('string widget = "popup"')
            meta.append(f'string options = "{esc_str(opts)}"')
    return _osl_meta(meta), (f"{uiname} {label_suffix}".strip() if (uiname and label_suffix) else uiname)


def pdefault(t, v, vrange=None, enums=None):
    if v in (None, ""):
        return None
    vs = v.strip()
    if vs == "":
        return '""' if t in ("string", "filename") else None
    if t == "float":
        try:
            fv = float(vs.split(",")[0].strip())
            if not math.isfinite(fv):
                return "0.0"
            fv = _clamp_val(fv, vrange)
            return repr(fv)
        except ValueError:
            return fl(vs.split(",")[0].strip())
    if t == "integer":
        try:
            iv = int(float(vs.split(",")[0].strip()))
            if enums:
                vals = [val for val, _ in enums]
                if iv not in vals:
                    iv = min(vals, key=lambda x: abs(x - iv))
            elif vrange is not None:
                iv = int(_clamp_val(iv, vrange))
            return str(iv)
        except ValueError:
            return vs.split(",")[0].strip()
    if t == "boolean": return "1" if vs.lower() in ("true", "1") else "0"
    if t in ("string", "filename"): return '"%s"' % esc_str(v)
    if t == "color3": return "color(%s)" % ", ".join(_split_nums(v, 3))
    if t == "vector3": return "vector(%s)" % ", ".join(_split_nums(v, 3))
    if t == "vector2":
        p = _split_nums(v, 2)
        return "vector(%s, %s, 0.0)" % (p[0], p[1])
    if t == "color4": return "color(%s)" % ", ".join(_split_nums(v, 4, "1.0")[:3])
    if t == "vector4": return "vector(%s)" % ", ".join(_split_nums(v, 4)[:3])
    return None


def pydefault(t, v, vrange=None, enums=None):
    if v in (None, ""):
        return PY_DEF.get(t)
    vs = v.strip()
    if t == "float":
        try:
            fv = float(vs.split(",")[0].strip())
            return float(_clamp_val(fv, vrange)) if math.isfinite(fv) else 0.0
        except ValueError:
            return 0.0
    if t == "integer":
        try:
            iv = int(float(vs.split(",")[0].strip()))
            if enums:
                vals = [val for val, _ in enums]
                if iv not in vals:
                    iv = min(vals, key=lambda x: abs(x - iv))
            elif vrange is not None:
                iv = int(_clamp_val(iv, vrange))
            return iv
        except ValueError:
            return 0
    if t == "boolean": return 1 if vs.lower() in ("true", "1") else 0
    if t in ("string", "filename"): return v
    if t == "color3":
        r, g, b = _split_py_nums(v, 3)
        return (r, g, b, 1.0)
    if t == "vector3":
        x, y, z = _split_py_nums(v, 3)
        return (x, y, z)
    if t == "vector2":
        x, y = _split_py_nums(v, 2)
        return (x, y, 0.0)
    if t == "color4":
        r, g, b, _ = _split_py_nums(v, 4, 1.0)
        return (r, g, b, 1.0)
    if t == "vector4":
        x, y, z, _ = _split_py_nums(v, 4, 0.0)
        return (x, y, z)
    return None


def alpha(v, dflt):
    if v in (None, ""):
        return dflt
    q = [x.strip() for x in str(v).replace(",", " ").split() if x.strip() != ""]
    if len(q) > 3:
        return fl(q[3])
    if len(q) == 1:
        return fl(q[0])
    return dflt


def py_alpha(v, dflt):
    if v in (None, ""):
        return dflt
    q = [x.strip() for x in str(v).replace(",", " ").split() if x.strip() != ""]
    val = q[3] if len(q) > 3 else (q[0] if len(q) == 1 else None)
    if val is None:
        return dflt
    try:
        fv = float(val)
        return fv if math.isfinite(fv) else dflt
    except ValueError:
        return dflt


def uv_fetch(var):
    """OSL statements that put the mesh's render UV map in `var` (a new vector). The ONE UV source for every
    MaterialX texcoord / UV default / empty position. Not `u, v`: in Cycles those are the triangle's
    barycentric coordinates, not the UV map. A mesh without UVs falls back to Generated coordinates."""
    return (
        f'vector {var} = vector(0.0); '
        f'if (isconnected(_mtlx_uv)) {{ '
        f'{var} = _mtlx_uv; '
        f'if ({var} == vector(0.0)) {{ '
        f'vector _chk_{var} = vector(0.0); '
        f'if (!getattribute("geom:uv", _chk_{var})) {{ '
        f'if (!getattribute("geom:generated", {var})) {var} = vector(0.0); '
        f'}} }} '
        f'}} else if (!getattribute("geom:uv", {var})) {{ '
        f'if (!getattribute("geom:generated", {var})) {var} = vector(0.0); '
        f'}}'
    )


def _geom_expr(geom):
    if geom == "UV0": return "uv"
    if geom == "Nworld": return "N"
    if geom == "Nobject": return 'normalize(vector(transform("common", "object", N)))'
    if geom == "Pworld": return "P"
    if geom == "Pobject": return 'vector(transform("common", "object", point(P)))'
    if geom == "Tworld": return "normalize(dPdu)"
    if geom == "Tobject": return 'normalize(vector(transform("common", "object", dPdu)))'
    if geom == "Bworld": return "normalize(cross(N, dPdu))"
    if geom == "Bobject": return 'normalize(vector(transform("common", "object", cross(N, dPdu))))'
    return None


_SSS_STYLE = {
    "none": "(diffuse(N) * 0.0)",
    "random_walk": 'bssrdf("random_walk", N, vector(radius[0], radius[1], radius[2]), albedo, "anisotropy", anisotropy)',
}


def _gpu_safe_subsurface(txt, style="none"):
    """The library calls subsurface_bssrdf(), which is not a standard OSL closure. Replace it with OSL's
    standard bssrdf(method, N, radius, albedo, ...); Cycles maps that to its native BSSRDF closure, the same
    kernel the Principled BSDF uses for subsurface."""
    repl = _SSS_STYLE.get(style, _SSS_STYLE["none"])
    txt = re.sub(r"subsurface_bssrdf\s*\(\s*N\s*,\s*albedo\s*,\s*1\.0\s*,\s*radius\s*,\s*anisotropy\s*\)", repl, txt)
    return re.sub(r"subsurface_bssrdf\s*\(\s*N\s*,\s*albedo\s*,\s*radius\s*,\s*anisotropy\s*\)", repl, txt)


def _sss_name(g):
    """Name stored on a node for the subsurface method it was written with."""
    return g if isinstance(g, str) and g in _SSS_STYLE else "none"


_SSS_LABEL = {
    "none": "Off",
    "random_walk": "Full BSSRDF (Random Walk)",
    "bssrdf": "old subsurface_bssrdf (crashes on GPU)",
}

