"""osl/mtlxlib"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy


def lib_roots():
    """MaterialX library folders in use (Library setting: Blender's own, add-on bundled or custom)."""
    from ..common.library import current_library_roots
    return [Path(r) for r in current_library_roots()]


def lib_label():
    return ", ".join(str(r) for r in lib_roots()) or "(none)"


# generated OSL, logs and compile probes live in the shared temp folder only
OUT = Path(bpy.app.tempdir or tempfile.gettempdir()) / "mtlx_temp" / "osl"


LOG_NAME = "mtlx_osl.log"


LOG_FILE = OUT / LOG_NAME


BATCH_LOG_NAME = "mtlx_osl_all.log"


BATCH_LOG_FILE = OUT / BATCH_LOG_NAME


OSLT = {"material": "surfaceshader", "MATERIAL": "surfaceshader", "integer": "int", "boolean": "int", "vector3": "vector", "color3": "color", "filename": "string",
        "matrix33": "matrix", "matrix44": "matrix"}


GEOM = {"Pobject": "P", "Pworld": "P", "Nobject": "N", "Nworld": "N",
        "Tworld": "normalize(dPdu)", "Tobject": "normalize(dPdu)",
        "Bworld": "normalize(cross(N, dPdu))", "Bobject": "normalize(cross(N, dPdu))"}


SHADER_OUTPUT_TYPES = {"surfaceshader", "volumeshader", "lightshader", "displacementshader", "BSDF", "EDF", "VDF"}


SURFACE_CATEGORIES = {"standard_surface", "open_pbr_surface"}


FALLBACK_INPUT_RANGES = {
    ("standard_surface", "diffuse_roughness"): (0.0, 1.0),
    ("standard_surface", "specular_roughness"): (0.0, 1.0),
    ("standard_surface", "sheen_roughness"): (0.0, 1.0),
    ("standard_surface", "coat_roughness"): (0.0, 1.0),
    ("open_pbr_surface", "base_diffuse_roughness"): (0.0, 1.0),
    ("open_pbr_surface", "specular_roughness"): (0.0, 1.0),
    ("open_pbr_surface", "fuzz_roughness"): (0.0, 1.0),
    ("open_pbr_surface", "coat_roughness"): (0.0, 1.0),
}


PRELUDE_STRUCTS = {
    "textureresource": "struct textureresource { string filename; string colorspace; };",
    "surfaceshader": "struct surfaceshader { closure color bsdf; closure color edf; float opacity; };",
    "displacementshader": "struct displacementshader { vector offset; float scale; };",
    "volumeshader": "struct volumeshader { closure color vdf; };",
    "lightshader": "struct lightshader { closure color intensity; vector direction; };",
    "vector2": "struct vector2 { float x; float y; };",
    "vector4": "struct vector4 { float x; float y; float z; float w; };",
    "color4": "struct color4 { color rgb; float a; };",
}


BSDF_STRUCT_DEF = "struct BSDF { closure color response; closure color throughput; };"


SWIZZLE_HELPER = """float _mx_swiz(float v[4], string ch, int i) {
    string c = substr(ch, i, 1);
    if (c == "r" || c == "x") return v[0];
    if (c == "g" || c == "y") return v[1];
    if (c == "b" || c == "z") return v[2];
    if (c == "a" || c == "w") return v[3];
    if (c == "1") return 1.0;
    return 0.0;
}"""


TRANSFORM_V4_HELPER = """vector4 _mx_transform_v4(matrix m, vector4 v) {
    vector4 r;
    r.x = v.x*m[0][0] + v.y*m[1][0] + v.z*m[2][0] + v.w*m[3][0];
    r.y = v.x*m[0][1] + v.y*m[1][1] + v.z*m[2][1] + v.w*m[3][1];
    r.z = v.x*m[0][2] + v.y*m[1][2] + v.z*m[2][2] + v.w*m[3][2];
    r.w = v.x*m[0][3] + v.y*m[1][3] + v.z*m[2][3] + v.w*m[3][3];
    return r;
}"""


STRUCT_FIELDS = {"vector2": ("x", "y"), "vector4": ("x", "y", "z", "w"), "color4": ("rgb", "a")}


BIN_OPS = {"add": "+", "subtract": "-", "multiply": "*", "divide": "/"}


UNARY_FUNCS = {"absval": "abs", "sign": "sign", "floor": "floor", "ceil": "ceil", "round": "round",
               "sin": "sin", "cos": "cos", "tan": "tan", "asin": "asin", "acos": "acos",
               "sqrt": "sqrt", "ln": "log", "exp": "exp"}


BIN_FUNCS = {"power": "pow", "min": "min", "max": "max", "atan2": "atan2"}


def write_log(lines, reset=False, sync_blend=True, log_name=LOG_NAME, log_file=LOG_FILE):
    text = "\n".join(lines) + "\n"
    OUT.mkdir(parents=True, exist_ok=True)
    if reset or not log_file.exists():
        log_file.write_text(text, encoding="utf-8")
    else:
        with log_file.open("a", encoding="utf-8") as f:
            f.write(text)
    if sync_blend:
        try:
            txt = bpy.data.texts.get(log_name) or bpy.data.texts.new(log_name)
            txt.clear()
            txt.write(log_file.read_text(encoding="utf-8"))
        except Exception as e:
            print("log sync to bpy.data.texts failed:", e)


def ot(t):
    return OSLT.get(t, t)


def fl(x):
    try:
        v = float(x)
        return repr(v) if math.isfinite(v) else "0.0"
    except ValueError:
        return x


def _split_nums(v, n, fill="0.0"):
    p = [fl(x.strip()) for x in str(v).replace(",", " ").split() if x.strip() != ""]
    if not p:
        return [fill] * n
    if len(p) == 1 and n > 1:
        return [p[0]] * n
    while len(p) < n:
        p.append(fill)
    return p[:n]


def _split_py_nums(v, n, fill=0.0):
    if v in (None, ""):
        return [fill] * n
    vals = []
    for x in str(v).replace(",", " ").split():
        xs = x.strip()
        if xs:
            try:
                fv = float(xs)
                vals.append(fv if math.isfinite(fv) else fill)
            except ValueError:
                vals.append(fill)
    if not vals:
        return [fill] * n
    if len(vals) == 1 and n > 1:
        return [vals[0]] * n
    while len(vals) < n:
        vals.append(fill)
    return vals[:n]


def esc_str(v):
    return (v or "").replace("\\", "\\\\").replace('"', '\\"')


def lit_default(t, struct_types=()):
    if t == "float": return "0.0"
    if t in ("integer", "boolean"): return "0"
    if t in ("string", "filename"): return '""'
    if t == "color3": return "color(0)"
    if t == "vector3": return "vector(0)"
    if t == "vector2": return "{0.0, 0.0}"
    if t == "vector4": return "{0.0, 0.0, 0.0, 0.0}"
    if t == "color4": return "{color(0), 1.0}"
    if t in ("matrix33", "matrix44"): return "matrix(1)"
    if t in ("BSDF", "EDF", "VDF"):
        return None if t in struct_types else "0"
    if t == "displacementshader": return "{vector(0), 1.0}"
    return None


def lit(t, v):
    if v is None:
        return None
    vs = v.strip()
    if vs == "":
        return '""' if t in ("string", "filename") else None
    if t == "float": return fl(vs.split(",")[0].strip())
    if t == "integer":
        try: return str(int(float(vs.split(",")[0].strip())))
        except ValueError: return vs.split(",")[0].strip()
    if t == "boolean": return "1" if vs.lower() in ("true", "1") else "0"
    if t in ("string", "filename"): return '"%s"' % esc_str(v)
    if t == "color3": return "color(%s)" % ", ".join(_split_nums(v, 3))
    if t == "vector3": return "vector(%s)" % ", ".join(_split_nums(v, 3))
    if t == "color4":
        p = _split_nums(v, 4, "1.0")
        return "{color(%s), %s}" % (", ".join(p[:3]), p[3])
    if t == "vector2": return "{%s}" % ", ".join(_split_nums(v, 2))
    if t == "vector4": return "{%s}" % ", ".join(_split_nums(v, 4))
    if t == "matrix33":
        p = _split_nums(v, 9)
        return "matrix(%s, %s, %s, 0.0, %s, %s, %s, 0.0, %s, %s, %s, 0.0, 0.0, 0.0, 0.0, 1.0)" % tuple(p)
    if t == "matrix44":
        p = _split_nums(v, 16)
        return "matrix(%s)" % ", ".join(p)
    return None


def _parse_mtlx_file(f, logs):
    try:
        return ET.parse(f).getroot()
    except Exception as e:
        txt = f.read_text(errors="replace")
        try:
            cleaned = re.sub(r"<!--.*?-->", "", txt, flags=re.S)
            cleaned = re.sub(r"&(?!amp;|lt;|gt;|quot;|apos;|#)", "&amp;", cleaned)
            return ET.fromstring(cleaned)
        except Exception:
            pass
        msg = f"parse error (regex fallback): {f.name}: {e}"
        print(msg)
        logs.append(msg)
        root = ET.Element("materialx")
        for tag in ("implementation", "nodedef", "nodegraph"):
            for m in re.finditer(rf"<{tag}\b([^>]*?)/>", txt, re.S):
                root.append(ET.Element(tag, dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', m.group(1)))))
            for m in re.finditer(rf"<{tag}\b([^>]*?)(?<!/)>(.*?)</{tag}>", txt, re.S):
                try:
                    root.append(ET.fromstring(f"<{tag}{m.group(1)}>{m.group(2)}</{tag}>"))
                except Exception:
                    if tag == "implementation":
                        root.append(ET.Element(tag, dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', m.group(1)))))
        return root


def _get_nd(lib, name):
    return lib.nd.get(name) or getattr(lib, "_fallback_nd", {}).get(name)


def nd_inputs(lib, nd):
    chain, cur, seen = [], nd, set()
    while cur is not None and cur.get("name") not in seen:
        seen.add(cur.get("name"))
        chain.append(cur)
        inh = cur.get("inherit")
        cur = _get_nd(lib, inh) if inh else None
    merged, order = {}, []
    for node in reversed(chain):
        for i in node.findall("input"):
            nm = i.get("name")
            if nm not in merged:
                merged[nm] = ET.Element("input", dict(i.attrib))
                order.append(nm)
            else:
                merged[nm].attrib.update(i.attrib)
    return [merged[nm] for nm in order]


def nd_outputs(lib, nd):
    chain, cur, seen = [], nd, set()
    while cur is not None and cur.get("name") not in seen:
        seen.add(cur.get("name"))
        chain.append(cur)
        inh = cur.get("inherit")
        cur = _get_nd(lib, inh) if inh else None
    merged, order = {}, []
    for node in reversed(chain):
        for o in node.findall("output"):
            nm = o.get("name")
            if nm not in merged:
                merged[nm] = o.get("type")
                order.append(nm)
            elif o.get("type"):
                merged[nm] = o.get("type")
    res = [(nm, merged[nm]) for nm in order if merged[nm]]
    if not res:
        for node in chain:
            if node.get("type"):
                return [("out", node.get("type"))]
    return res or [("out", "float")]


class Lib:
    """Index of nodedefs / genosl implementations / nodegraphs / genosl .osl + .h files (read-only)."""
    def _scan_files(s, roots, primary=True):
        h_decls = {}
        for f in sorted({p for r in roots for p in r.rglob("*")}):
            if f.suffix in (".osl", ".h") and "genosl" in f.parts:
                s.files.setdefault(f.name, f)
                if f.suffix == ".h":
                    txt = f.read_text(errors="replace")
                    for st in ("BSDF", "EDF", "VDF"):
                        if re.search(rf"\bstruct\s+{st}\b", txt):
                            if primary or st not in s.struct_defs:
                                s.struct_types.add(st)
                            s.struct_defs.setdefault(st, f)
                    for m in re.finditer(r"^\s*(?!if\b|else\b|return\b|for\b|while\b)(?:\w+\s+)+(mx_\w+)\s*\(", txt, re.M):
                        fn = m.group(1)
                        tail = txt[m.end():m.end() + 400]
                        is_def = "{" in tail and (";" not in tail or tail.index("{") < tail.index(";"))
                        if is_def:
                            s.h_funcs.setdefault(fn, f)
                        else:
                            h_decls.setdefault(fn, f)
            elif f.suffix == ".mtlx":
                root = _parse_mtlx_file(f, s.logs)
                for e in root:
                    n = e.get("name")
                    if e.tag == "nodedef":
                        if primary:
                            s.nd[n] = e
                            s.bynode.setdefault(e.get("node"), []).append(e)
                        elif n and n not in s.nd:
                            # Keep bundled-only internal/support defs available for fallback nodegraphs/impls
                            s._fallback_nd[n] = e
                    elif e.tag == "implementation":
                        tgt = e.get("target", "")
                        nd_ref = e.get("nodedef")
                        if not nd_ref:
                            continue
                        if primary:
                            if tgt == "genosl" or (not tgt and nd_ref not in s.impl):
                                s.impl[nd_ref] = e
                        else:
                            if tgt == "genosl":
                                s.impl.setdefault(nd_ref, e)
                            elif not tgt:
                                s.impl.setdefault(nd_ref, e)
                    elif e.tag == "nodegraph":
                        if primary:
                            if n:
                                s.ngn[n] = e
                            if e.get("nodedef"):
                                s.ng[e.get("nodedef")] = e
                        else:
                            if n:
                                s.ngn.setdefault(n, e)
                            if e.get("nodedef"):
                                s.ng.setdefault(e.get("nodedef"), e)
        for fn, f in h_decls.items():
            s.h_funcs.setdefault(fn, f)

    def __init__(s):
        from ..common.library import _mtlx_bundled_library_dir
        s.nd, s.impl, s.ng, s.ngn, s.files, s.bynode, s.h_funcs, s.logs = {}, {}, {}, {}, {}, {}, {}, []
        s.struct_defs, s.struct_types = {}, set()
        s._fallback_nd = {}
        roots = lib_roots()
        s.roots = [str(r) for r in roots]
        if roots:
            s._scan_files(roots, primary=True)
            bundled = _mtlx_bundled_library_dir()
            if bundled:
                bundled_path = Path(bundled)
                try:
                    resolved_roots = {r.resolve() for r in roots}
                    bundled_resolved = bundled_path.resolve()
                except OSError:
                    resolved_roots = set(roots)
                    bundled_resolved = bundled_path
                if bundled_resolved not in resolved_roots:
                    s._scan_files([bundled_path], primary=False)
                    # Add any NodeDefs referenced only inside fallback nodegraphs without polluting main UI defs
                    for n, e in s._fallback_nd.items():
                        s.bynode.setdefault(e.get("node"), [])
                        if e not in s.bynode[e.get("node")] and n not in s.nd:
                            s.bynode[e.get("node")].append(e)
        else:
            s.logs.append(f"WARNING: MaterialX library path not found: {lib_label()}")
        s.bsdf_is_struct = "BSDF" in s.struct_types
        s.logs.append(f"indexed {len(s.nd)} nodedefs, {len(s.impl)} genosl impls, {len(s.ng)} nodegraphs from {lib_label()}")
        write_log([f"=== MaterialX OSL log ({datetime.now():%Y-%m-%d %H:%M:%S}) ==="] + s.logs,
                  reset=True, sync_blend=False)

    def find(s, node, typ=None):
        for nd in s.bynode.get(node, []):
            if typ is None or nd_outputs(s, nd)[0][1] == typ:
                return nd
        return None
