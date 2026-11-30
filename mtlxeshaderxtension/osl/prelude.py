"""osl/prelude"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from .mtlxlib import BSDF_STRUCT_DEF, OUT, PRELUDE_STRUCTS, TRANSFORM_V4_HELPER


def _strip_comments(src):
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    return re.sub(r"//[^\n]*", "", src)


def split_osl_blocks(src):
    """Split OSL source into top-level blocks (preprocessor lines, structs, functions, shader)."""
    blocks = []
    n = len(src)
    i = 0
    start = 0
    brace = 0
    paren = 0
    in_preproc = False
    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            nl = src.find("\n", i)
            i = n if nl == -1 else nl
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            end = src.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        if c in ('"', "'"):
            q = c
            i += 1
            while i < n:
                if src[i] == "\\":
                    i += 2
                elif src[i] == q:
                    i += 1
                    break
                else:
                    i += 1
            continue
        if brace == 0 and paren == 0:
            if not in_preproc and c == "#" and src[start:i].strip() == "":
                in_preproc = True
            if in_preproc and c == "\n" and (i == 0 or src[i - 1] != "\\"):
                blk = src[start:i + 1]
                if blk.strip():
                    blocks.append(blk)
                start = i + 1
                in_preproc = False
                i += 1
                continue
        if not in_preproc:
            if c == "(":
                paren += 1
            elif c == ")" and paren > 0:
                paren -= 1
            elif c == "{":
                brace += 1
            elif c == "}" and brace > 0:
                brace -= 1
                if brace == 0 and paren == 0:
                    j = i + 1
                    while j < n and src[j] in " \t\r\n":
                        j += 1
                    if j < n and src[j] == ";":
                        i = j
                    blk = src[start:i + 1]
                    if blk.strip():
                        blocks.append(blk)
                    start = i + 1
            elif c == ";" and brace == 0 and paren == 0:
                blk = src[start:i + 1]
                if blk.strip():
                    blocks.append(blk)
                start = i + 1
        i += 1
    if start < n and src[start:].strip():
        blocks.append(src[start:])
    return blocks


_TEXRES = {}


def _impl_takes_texres(lib, impl):
    """True when the genosl file of this implementation takes a textureresource (image nodes)."""
    if not impl or not impl.get("file"):
        return False
    f = lib.files.get(impl.get("file"))
    if f is None:
        return False
    if f not in _TEXRES:
        _TEXRES[f] = "textureresource" in f.read_text(errors="replace")
    return _TEXRES[f]


def clear_caches():
    _TEXRES.clear()
    _SAFE_OSL_HASHES.clear()


def _clamp_stmt(t, var, p, lo, hi):
    if t == "integer":
        return f"int {var} = isconnected({p}) ? {p} : int(clamp(float({p}), {lo}, {hi}));"
    return f"float {var} = isconnected({p}) ? {p} : clamp({p}, {lo}, {hi});"


def _out_type(nd, t):
    """volumematerial's 'material' output is a volume shader."""
    return "volumeshader" if (nd.get("node") == "volumematerial" and t == "material") else t


def _mat_terms(fn):
    return ", ".join(fn(i, j) for i in range(4) for j in range(4))


# OSL has no matrix +,-,/ and no M_FLOAT_EPS; these helpers provide them (unused helpers are harmless).
MAT_HELPERS = (
    "float _mx_fop(float x0, float y0, int op, int rev) {\n"
    "    float x = x0; float y = y0;\n    if (rev == 1) { x = y0; y = x0; }\n"
    "    if (op == 0) return x + y;\n    if (op == 1) return x - y;\n    if (op == 2) return x * y;\n"
    "    return (y != 0.0) ? x / y : 0.0;\n}\n"
    "matrix _mx_mop(matrix a, matrix b, int op) {\n    return matrix(%s);\n}\n"
    "matrix _mx_mops(matrix a, float s, int op, int rev) {\n    return matrix(%s);\n}\n"
) % (_mat_terms(lambda i, j: f"_mx_fop(a[{i}][{j}], b[{i}][{j}], op, 0)"),
     _mat_terms(lambda i, j: f"_mx_fop(a[{i}][{j}], s, op, rev)"))


MAT_TYPES = ("matrix33", "matrix44")


def build_prelude(combined, lib):
    clean = _strip_comments(combined)
    lines = ['#include "stdosl.h"', "#ifndef M_FLOAT_EPS\n#define M_FLOAT_EPS 0.000001\n#endif", MAT_HELPERS]
    for macro in ("BSDF", "EDF", "VDF"):
        has_struct = bool(re.search(rf"\bstruct\s+{macro}\b", clean))
        has_def = bool(re.search(rf"^\s*#\s*define\s+{macro}\b", clean, re.M))
        if macro == "BSDF" and lib.bsdf_is_struct:
            if not has_struct:
                lines.append(BSDF_STRUCT_DEF)
        elif not has_struct and not has_def:
            lines.append(f"#define {macro} closure color")
    for sname, sdef in PRELUDE_STRUCTS.items():
        has_struct = bool(re.search(rf"\bstruct\s+{sname}\b", clean))
        has_inc = bool(re.search(rf'#\s*include\s+[<"]{sname}\.h[>"]', clean))
        if not has_struct and not has_inc:
            lines.append(sdef)
    return "\n".join(lines) + "\n"


def fix_struct_ops(src):
    """Rewrite unsupported OSL struct ops (mx_square) and vector4 transform() calls without overloading built-in transform."""
    def r(m):
        t, a = m.group(1), m.group(2)
        if t == "color4":
            return f"color4 mx_square(color4 {a}) {{ color4 r; r.rgb = {a}.rgb * {a}.rgb; r.a = {a}.a * {a}.a; return r; }}"
        body = "".join(f"r.{c} = {a}.{c} * {a}.{c}; " for c in ("xy" if t == "vector2" else "xyzw"))
        return f"{t} mx_square({t} {a}) {{ {t} r; {body}return r; }}"
    src = re.sub(r"\b(vector2|vector4|color4)\s+mx_square\s*\(\s*\1\s+(\w+)\s*\)\s*\{[^{}]*\}", r, src)

    if re.search(r"\bvector4\s+transform\s*\(", src):
        src = re.sub(r"\bvector4\s+transform\s*\(", "vector4 _mx_transform_v4(", src)

    arg_pat = r"(?:[^,;()]+|\([^()]*\))+"
    out_blocks = []
    for blk in split_osl_blocks(src):
        b = re.sub(r"(\bvector4\s+\w+\s*=\s*)transform\s*\(", r"\1_mx_transform_v4(", blk)
        if re.search(r"\btransform\s*\(", b):
            if re.search(r"\bmx_transform\w*vector4\b", b):
                b = re.sub(rf"\btransform\s*\(\s*({arg_pat})\s*,\s*([^,;()]+)\s*\)", r"_mx_transform_v4(\1, \2)", b)
            v4_vars = set(re.findall(r"\bvector4\s+(\w+)", b))
            non_v4 = set(re.findall(r"\b(?:vector|point|normal|color|float|int|matrix)\s+(\w+)", b))
            safe_v4 = v4_vars - non_v4
            if safe_v4:
                vpat = "|".join(re.escape(v) for v in sorted(safe_v4, key=len, reverse=True))
                b = re.sub(rf"\btransform\s*\(\s*({arg_pat})\s*,\s*({vpat})\s*\)", r"_mx_transform_v4(\1, \2)", b)
        out_blocks.append(b)
    src = "\n".join(out_blocks)

    if "_mx_transform_v4(" in src and not re.search(r"\bvector4\s+_mx_transform_v4\s*\(", src):
        m_v4 = re.search(r"\bstruct\s+vector4\s*\{[^}]*\}\s*;", src)
        if m_v4:
            pos = m_v4.end()
        else:
            m_inc = re.search(r'^#include\s+"stdosl\.h"\s*\n', src)
            pos = m_inc.end() if m_inc else 0
        src = src[:pos] + "\n" + TRANSFORM_V4_HELPER + "\n" + src[pos:]
    return src


_CHECK_PY = """
import addon_utils, bpy, sys
p = sys.argv[-1]
src = open(p, encoding='utf-8').read()
if 'CYCLES' not in {e.identifier for e in bpy.types.RenderSettings.bl_rna.properties['engine'].enum_items}:
    addon_utils.enable('cycles')
bpy.context.scene.render.engine = 'CYCLES'
bpy.context.scene.cycles.shading_system = True
txt = bpy.data.texts.new('_mtlx_check.osl')
txt.write(src)
mat = bpy.data.materials.new('_mtlx_check')
mat.use_nodes = True
node = mat.node_tree.nodes.new('ShaderNodeScript')
node.mode = 'INTERNAL'
node.script = txt
print('__MTLX_CHECK_OK__', flush=True)
"""


_BATCH_PY = """
import addon_utils, bpy, json, sys
manifest_path, prog_path, start_idx = sys.argv[-3], sys.argv[-2], int(sys.argv[-1])
items = json.loads(open(manifest_path, encoding='utf-8').read())
if 'CYCLES' not in {e.identifier for e in bpy.types.RenderSettings.bl_rna.properties['engine'].enum_items}:
    addon_utils.enable('cycles')
bpy.context.scene.render.engine = 'CYCLES'
bpy.context.scene.cycles.shading_system = True
txts = [bpy.data.texts.new('_mtlx_b0.osl'), bpy.data.texts.new('_mtlx_b1.osl')]
mat = bpy.data.materials.new('_mtlx_batch')
mat.use_nodes = True
nt = mat.node_tree
for idx in range(start_idx, len(items)):
    nd_name, osl_path = items[idx]
    with open(prog_path, 'a', encoding='utf-8') as pf:
        pf.write(json.dumps({'ev': 'start', 'idx': idx, 'nd': nd_name}) + '\\n')
        pf.flush()
    print(f'@@MTLX_BEGIN:{nd_name}', flush=True)
    src = open(osl_path, encoding='utf-8').read()
    t = txts[idx & 1]
    t.clear()
    t.write(src)
    node = nt.nodes.new('ShaderNodeScript')
    node.mode = 'INTERNAL'
    node.script = t
    ok = bool(node.inputs or node.outputs)
    nt.nodes.remove(node)
    print(f'@@MTLX_END:{nd_name}:{int(ok)}', flush=True)
    with open(prog_path, 'a', encoding='utf-8') as pf:
        pf.write(json.dumps({'ev': 'done', 'idx': idx, 'nd': nd_name, 'ok': ok}) + '\\n')
        pf.flush()
print('__MTLX_BATCH_DONE__', flush=True)
"""


_SAFE_OSL_HASHES = set()


def _run_osl_probe(src_text):
    OUT.mkdir(parents=True, exist_ok=True)
    probe = OUT / "_probe_compile.osl"
    probe.write_text(src_text, encoding="utf-8")
    kw = {"capture_output": True, "text": True, "timeout": 25}
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        res = subprocess.run(
            [bpy.app.binary_path, "-b", "--factory-startup", "--python-expr", _CHECK_PY, "--", str(probe)],
            **kw,
        )
        ok = "__MTLX_CHECK_OK__" in (res.stdout or "")
        return ok, res.returncode, (res.stdout or "") + (res.stderr or "")
    except Exception as e:
        return True, 0, f"probe skipped: {e}"


def _bisect_osl_crash(src):
    blocks = split_osl_blocks(src)
    if len(blocks) <= 1:
        return ["  (unable to bisect: single block)"]
    shader_idx = next((i for i, b in enumerate(blocks) if re.search(r"^\s*shader\s+\w+\s*\(", b, re.M)), len(blocks))
    dummy_shader = "\nshader _mtlx_probe(output float _o = 0.0) { _o = 1.0; }\n"

    if shader_idx > 0:
        ok, rc, _ = _run_osl_probe("\n".join(blocks[:shader_idx]) + dummy_shader)
        if not ok:
            lo, hi = 0, shader_idx - 1
            while lo < hi:
                mid = (lo + hi) // 2
                ok_m, _, _ = _run_osl_probe("\n".join(blocks[:mid + 1]) + dummy_shader)
                if ok_m:
                    lo = mid + 1
                else:
                    hi = mid
            culprit = blocks[lo].strip()
            preview = "\n".join("    " + l for l in culprit.splitlines()[:40])
            return [
                f"  CRASH ISOLATED in header/source block #{lo + 1}/{shader_idx} (rc={rc}):",
                preview,
            ]

    if shader_idx < len(blocks):
        sh_blk = blocks[shader_idx]
        m = re.search(r"^(.*?\)\s*\{)(.*)\}\s*$", sh_blk, re.S)
        if m:
            sh_head, sh_body = m.group(1), m.group(2).splitlines()
            prefix = "\n".join(blocks[:shader_idx]) + "\n" + sh_head + "\n"
            lo, hi = 0, len(sh_body) - 1
            while lo < hi:
                mid = (lo + hi) // 2
                ok_m, _, _ = _run_osl_probe(prefix + "\n".join(sh_body[:mid + 1]) + "\n}\n")
                if ok_m:
                    lo = mid + 1
                else:
                    hi = mid
            ctx = sh_body[max(0, lo - 2):min(len(sh_body), lo + 3)]
            return [
                f"  CRASH ISOLATED in shader body line #{lo + 1}/{len(sh_body)}:",
                "\n".join("    " + l for l in ctx),
            ]
    return ["  (crash occurred in shader compilation; see _last_compile.osl)"]


def safe_check_osl(src):
    h = hashlib.sha256(src.encode("utf-8", errors="replace")).hexdigest()
    if h in _SAFE_OSL_HASHES:
        return True, [], ""
    ok, rc, out = _run_osl_probe(src)
    if ok:
        _SAFE_OSL_HASHES.add(h)
        return True, [], out
    info = [f"  ERROR: oslcomp.dll crashed in probe (returncode={rc}) — main Blender process protected!"]
    info.extend(_bisect_osl_crash(src))
    return False, info, out
