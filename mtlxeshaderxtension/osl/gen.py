"""osl/gen"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from .mtlxlib import BIN_FUNCS, BIN_OPS, GEOM, STRUCT_FIELDS, SWIZZLE_HELPER, UNARY_FUNCS, lit, lit_default, nd_inputs, nd_outputs, ot
from .params import uv_fetch
from .prelude import MAT_TYPES, _impl_takes_texres, _out_type


UDIM_MAX = 16  # tiles of one <UDIM> set an ND image node can use (hidden _mtlx_udim_* params)


def _supports_native_inv_abbe():
    ver = getattr(getattr(bpy, "app", None), "version", None)
    if isinstance(ver, (tuple, list)) and len(ver) >= 2:
        return tuple(ver[:2]) >= (5, 3)
    return True


def _dielectric_disp_helper(bsdf_is_struct, native_inv_abbe):
    assign_head = "bsdf.throughput = color(0);\n    bsdf.response" if bsdf_is_struct else "bsdf"
    if native_inv_abbe:
        disp_body = (
            "        float eta = max(ior, 1.0e-5);\n"
            "        float f0_s = (eta - 1.0) / (eta + 1.0);\n"
            "        color F0 = color(f0_s * f0_s);\n"
            f"        {assign_head} = weight * generalized_schlick_bsdf(N, U, reflection_tint, transmission_tint, roughness.x, roughness.y, F0, color(1.0), -eta, distribution, \"thinfilm_thickness\", thinfilm_thickness, \"thinfilm_ior\", thinfilm_ior, \"inv_abbe\", inv_abbe);"
        )
    else:
        disp_body = (
            "        float dn = (ior - 1.0) * inv_abbe;\n"
            "        float ior_r = max(1.0e-4, ior - 0.35 * dn);\n"
            "        float ior_g = max(1.0e-4, ior);\n"
            "        float ior_b = max(1.0e-4, ior + 0.65 * dn);\n"
            "        color tr = color(transmission_tint[0], 0.0, 0.0);\n"
            "        color tg = color(0.0, transmission_tint[1], 0.0);\n"
            "        color tb = color(0.0, 0.0, transmission_tint[2]);\n"
            "        closure color bx = dielectric_bsdf(N, U, color(0.0), tr, roughness.x, roughness.y, ior_r, distribution, \"thinfilm_thickness\", thinfilm_thickness, \"thinfilm_ior\", thinfilm_ior)\n"
            "                         + dielectric_bsdf(N, U, color(0.0), tg, roughness.x, roughness.y, ior_g, distribution, \"thinfilm_thickness\", thinfilm_thickness, \"thinfilm_ior\", thinfilm_ior)\n"
            "                         + dielectric_bsdf(N, U, color(0.0), tb, roughness.x, roughness.y, ior_b, distribution, \"thinfilm_thickness\", thinfilm_thickness, \"thinfilm_ior\", thinfilm_ior);\n"
            "        if (scatter_mode == \"RT\") bx += dielectric_bsdf(N, U, reflection_tint, color(0.0), roughness.x, roughness.y, ior, distribution, \"thinfilm_thickness\", thinfilm_thickness, \"thinfilm_ior\", thinfilm_ior);\n"
            f"        {assign_head} = weight * bx;"
        )
    return (
        "void _mx_dielectric_bsdf_disp(float weight, color tint, float ior, vector2 roughness, "
        "float thinfilm_thickness, float thinfilm_ior, normal N, vector U, string distribution, "
        "string scatter_mode, float inv_abbe, output BSDF bsdf)\n"
        "{\n"
        "    color reflection_tint = (scatter_mode == \"T\") ? color(0.0) : tint;\n"
        "    color transmission_tint = (scatter_mode == \"R\") ? color(0.0) : tint;\n"
        "    if (scatter_mode == \"R\" || inv_abbe <= 0.0) {\n"
        f"        {assign_head} = weight * dielectric_bsdf(N, U, reflection_tint, transmission_tint, roughness.x, roughness.y, ior, distribution, \"thinfilm_thickness\", thinfilm_thickness, \"thinfilm_ior\", thinfilm_ior);\n"
        "    } else {\n"
        f"{disp_body}\n"
        "    }\n"
        "}"
    )


class Gen:
    def __init__(s, lib):
        s.lib, s.L, s.hdrs, s.hdr_paths, s.srcs, s.seen, s.n, s.rep, s.has_swiz = lib, [], [], [], [], set(), 0, [], False
        s.has_disp, s._inv_abbe_var = False, None

    def uid(s):
        s.n += 1
        return s.n

    def decl(s, t, name, init=None):
        s.L.append(f"{ot(t)} {name}" + (f" = {init}" if init is not None else "") + ";")
        if init is None:
            if t == "surfaceshader":
                s.L.append(f"{name}.bsdf = 0; {name}.edf = 0; {name}.opacity = 1.0;")
            elif t == "volumeshader":
                s.L.append(f"{name}.vdf = 0;")
            elif t == "lightshader":
                s.L.append(f"{name}.intensity = 0; {name}.direction = vector(0);")
            elif t == "BSDF" and s.lib.bsdf_is_struct:
                s.L.append(f"{name}.response = 0; {name}.throughput = color(0);")
        return name

    def _collect_file(s, p, is_header=True, insert_at=None):
        if p in s.seen:
            return
        s.seen.add(p)
        out = []
        for line in p.read_text(errors="replace").splitlines():
            if re.match(r"\s*#\s*pragma\s+once\b", line):
                continue
            m = re.match(r'\s*#include\s+[<"]([^">]+)[>"]', line)
            if m:
                inc_name = Path(m.group(1)).name.replace("$fileTransformUv", "mx_transform_uv.osl")
                if inc_name == "stdosl.h":
                    continue
                inc = s.lib.files.get(inc_name)
                if inc:
                    if inc not in s.seen:
                        s._collect_file(inc, is_header=True, insert_at=insert_at)
                    continue
            out.append(line)
        txt = "\n".join(out)
        txt = re.sub(r"\bMATERIAL\b", "surfaceshader", txt)
        if is_header:
            if insert_at is not None:
                s.hdrs.insert(insert_at[0], txt)
                s.hdr_paths.insert(insert_at[0], p)
                insert_at[0] += 1
            else:
                s.hdrs.append(txt)
                s.hdr_paths.append(p)
        else:
            s.srcs.append(txt)

    def add_header(s, p, insert_before=None):
        if isinstance(p, str):
            p = s.lib.files.get(Path(p).name)
        if p and p not in s.seen:
            pos = [insert_before] if insert_before is not None else None
            s._collect_file(p, is_header=True, insert_at=pos)

    def add_source(s, fname):
        p = s.lib.files.get(Path(fname).name)
        if not p:
            raise RuntimeError(f"source file not found in library: {fname}")
        if p not in s.seen:
            s._collect_file(p, is_header=False)

    def ensure_swiz(s):
        if not s.has_swiz:
            s.has_swiz = True
            s.hdrs.append(SWIZZLE_HELPER)
            s.hdr_paths.append(None)

    def ensure_dielectric_disp(s):
        if not s.has_disp:
            s.has_disp = True
            s.srcs.append(_dielectric_disp_helper(s.lib.bsdf_is_struct, _supports_native_inv_abbe()))

    def _emit_surface_dispersion(s, node, iv):
        if node == "open_pbr_surface" and "transmission_dispersion_scale" in iv and "transmission_dispersion_abbe_number" in iv:
            u = s.uid()
            sc = f"_mx_disp_s_{u}"
            ab = f"_mx_disp_a_{u}"
            va = f"_mx_inv_abbe_{u}"
            s.L.append(f"float {sc} = clamp({iv['transmission_dispersion_scale'][0]}, 0.0, 1.0);")
            s.L.append(f"float {ab} = max({iv['transmission_dispersion_abbe_number'][0]}, 0.0);")
            s.L.append(f"float {va} = ({ab} > 0.0) ? ({sc} / {ab}) : 0.0;")
            return va
        if node == "standard_surface" and "transmission_dispersion" in iv:
            u = s.uid()
            ab = f"_mx_disp_a_{u}"
            va = f"_mx_inv_abbe_{u}"
            s.L.append(f"float {ab} = max({iv['transmission_dispersion'][0]}, 0.0);")
            s.L.append(f"float {va} = ({ab} > 0.0) ? (1.0 / {ab}) : 0.0;")
            return va
        if node == "gltf_pbr" and "dispersion" in iv:
            u = s.uid()
            va = f"_mx_inv_abbe_{u}"
            s.L.append(f"float {va} = max({iv['dispersion'][0]}, 0.0) / 20.0;")
            return va
        return None

    def resolve_headers(s, extra_lines=()):
        if "mx_funcs.h" in s.lib.files:
            mx_p = s.lib.files["mx_funcs.h"]
            if mx_p not in s.seen:
                s.add_header(mx_p, insert_before=0)
            elif mx_p in s.hdr_paths:
                idx = s.hdr_paths.index(mx_p)
                if idx != 0:
                    s.hdr_paths.insert(0, s.hdr_paths.pop(idx))
                    s.hdrs.insert(0, s.hdrs.pop(idx))
        min_idx = 1 if ("mx_funcs.h" in s.lib.files and s.hdr_paths and s.hdr_paths[0] == s.lib.files["mx_funcs.h"]) else 0

        blob0 = "\n".join(s.hdrs + s.srcs + list(extra_lines) + s.L)
        for st in sorted(s.lib.struct_types):
            if re.search(rf"\b{st}\b", blob0) and st in s.lib.struct_defs:
                s.add_header(s.lib.struct_defs[st], insert_before=min_idx)

        for _ in range(12):
            added = False
            body_blob = "\n".join(s.srcs + list(extra_lines) + s.L)
            for fn in sorted(set(re.findall(r"\b(mx_\w+)\s*\(", body_blob))):
                hp = s.lib.h_funcs.get(fn)
                if hp and hp not in s.seen:
                    s.add_header(hp)
                    added = True
            i = 0
            while i < len(s.hdrs):
                htxt = s.hdrs[i]
                before_len = len(s.hdrs)
                for fn in sorted(set(re.findall(r"\b(mx_\w+)\s*\(", htxt))):
                    hp = s.lib.h_funcs.get(fn)
                    if hp and hp not in s.seen:
                        s.add_header(hp, insert_before=max(i, min_idx))
                        added = True
                i += 1 + (len(s.hdrs) - before_len)
            if not added:
                break

    def conv(s, v, st, dt):
        if st == dt:
            return v
        n = f"cv{s.uid()}"
        if st == "float" and dt in ("color3", "vector3"): return s.decl(dt, n, f"{ot(dt)}({v})")
        if st == "float" and dt == "vector2": return s.decl(dt, n, f"{{{v}, {v}}}")
        if st == "float" and dt == "vector4": return s.decl(dt, n, f"{{{v}, {v}, {v}, {v}}}")
        if st == "float" and dt == "color4": return s.decl(dt, n, f"{{color({v}), {v}}}")
        if st in ("integer", "boolean") and dt == "float": return s.decl(dt, n, f"float({v})")
        if st in ("integer", "boolean") and dt in ("color3", "vector3"): return s.decl(dt, n, f"{ot(dt)}(float({v}))")
        if st in ("integer", "boolean") and dt == "vector2": return s.decl(dt, n, f"{{float({v}), float({v})}}")
        if st in ("integer", "boolean") and dt == "vector4": return s.decl(dt, n, f"{{float({v}), float({v}), float({v}), float({v})}}")
        if st in ("integer", "boolean") and dt == "color4": return s.decl(dt, n, f"{{color(float({v})), float({v})}}")
        if st == "float" and dt in ("integer", "boolean"): return s.decl(dt, n, f"int({v})")
        if st in ("integer", "boolean") and dt in ("integer", "boolean"): return s.decl(dt, n, v)
        if st == "color3" and dt == "vector3": return s.decl(dt, n, f"vector({v}[0], {v}[1], {v}[2])")
        if st == "vector3" and dt == "color3": return s.decl(dt, n, f"color({v}[0], {v}[1], {v}[2])")
        if st == "vector2" and dt == "vector3": return s.decl(dt, n, f"vector({v}.x, {v}.y, 0.0)")
        if st == "vector3" and dt == "vector2": return s.decl(dt, n, f"{{{v}[0], {v}[1]}}")
        if st == "vector3" and dt == "vector4": return s.decl(dt, n, f"{{{v}[0], {v}[1], {v}[2], 1.0}}")
        if st == "vector4" and dt == "vector3": return s.decl(dt, n, f"vector({v}.x, {v}.y, {v}.z)")
        if st == "color4" and dt == "color3": return s.decl(dt, n, f"{v}.rgb")
        if st == "color3" and dt == "color4": return s.decl(dt, n, f"{{{v}, 1.0}}")
        if st == "vector4" and dt == "color4": return s.decl(dt, n, f"{{color({v}.x, {v}.y, {v}.z), {v}.w}}")
        if st == "color4" and dt == "vector4": return s.decl(dt, n, f"{{{v}.rgb[0], {v}.rgb[1], {v}.rgb[2], {v}.a}}")
        if st == "color3" and dt == "float": return s.decl(dt, n, f"(({v}[0] + {v}[1] + {v}[2]) / 3.0)")
        if st == "BSDF" and dt == "surfaceshader":
            s.decl(dt, n)
            b = f"{v}.response" if s.lib.bsdf_is_struct else v
            s.L.append(f"{n}.bsdf = {b};")
            return n
        if st == "EDF" and dt == "surfaceshader":
            s.decl(dt, n)
            s.L.append(f"{n}.edf = {v};")
            return n
        if st == "surfaceshader" and dt == "BSDF":
            if s.lib.bsdf_is_struct:
                s.decl(dt, n)
                s.L.append(f"{n}.response = {v}.bsdf;")
                return n
            return s.decl(dt, n, f"{v}.bsdf")
        if st == "surfaceshader" and dt == "EDF": return s.decl(dt, n, f"{v}.edf")
        if st in ("matrix33", "matrix44") and dt in ("matrix33", "matrix44"): return v
        s.rep.append(f"   !! no conversion {st}->{dt}")
        return None

    def pick(s, e):
        if e.get("nodedef") in s.lib.nd:
            return s.lib.nd[e.get("nodedef")]
        if e.get("nodedef") in getattr(s.lib, "_fallback_nd", ()):
            return s.lib._fallback_nd[e.get("nodedef")]
        node_name = e.get("node") or e.tag
        t = e.get("type")
        given = {i.get("name"): i.get("type") for i in e.findall("input")}
        best = None
        for nd in s.lib.bynode.get(node_name, []):
            nd_out_t = nd_outputs(s.lib, nd)[0][1]
            if t and t != "multioutput" and nd_out_t != t:
                continue
            have = {i.get("name"): i.get("type") for i in nd_inputs(s.lib, nd)}
            if all(have.get(k) == v for k, v in given.items() if v):
                if t and all(have.get(k) == t for k in given if k not in have):
                    return nd
                if best is None:
                    best = nd
        return best

    def _emit_field_op(s, outv, outt, expr_fn):
        if outt in STRUCT_FIELDS:
            for fld in STRUCT_FIELDS[outt]:
                s.L.append(f"{outv}.{fld} = {expr_fn(fld)};")
        elif outt == "surfaceshader":
            s.L.append(f"{outv}.bsdf = {expr_fn('bsdf')};")
            s.L.append(f"{outv}.edf = {expr_fn('edf')};")
            s.L.append(f"{outv}.opacity = {expr_fn('opacity')};")
        else:
            s.L.append(f"{outv} = {expr_fn(None)};")

    def _fld(s, v, t, fld):
        if fld is None:
            return v
        if t in STRUCT_FIELDS or t == "surfaceshader":
            return f"{v}.{fld}"
        return v

    def _to_vec4_arr(s, v, t, arr):
        if t == "float":
            s.L.append(f"float {arr}[4] = {{{v}, {v}, {v}, {v}}};")
        elif t == "integer":
            s.L.append(f"float {arr}[4] = {{float({v}), float({v}), float({v}), float({v})}};")
        elif t == "vector2":
            s.L.append(f"float {arr}[4] = {{{v}.x, {v}.y, 0.0, 1.0}};")
        elif t in ("vector3", "color3"):
            s.L.append(f"float {arr}[4] = {{{v}[0], {v}[1], {v}[2], 1.0}};")
        elif t == "vector4":
            s.L.append(f"float {arr}[4] = {{{v}.x, {v}.y, {v}.z, {v}.w}};")
        elif t == "color4":
            s.L.append(f"float {arr}[4] = {{{v}.rgb[0], {v}.rgb[1], {v}.rgb[2], {v}.a}};")
        else:
            s.L.append(f"float {arr}[4] = {{0.0, 0.0, 0.0, 0.0}};")

    def emit_shim(s, nd, iv, ov):
        node = nd.get("node")
        out_name, (outv, out_t) = next(iter(ov.items()))
        g = lambda k: iv[k][0]
        gt = lambda k: iv[k][1]
        bsdf_resp = (lambda k: f"{g(k)}.response") if s.lib.bsdf_is_struct else g

        if node == "constant":
            s.L.append(f"{outv} = {g('value')};"); return True
        if node == "dot":
            s.L.append(f"{outv} = {g('in')};"); return True
        if node == "surface":
            s.L.append(f"{outv}.bsdf = {bsdf_resp('bsdf')}; {outv}.edf = {g('edf')}; {outv}.opacity = {g('opacity')};"); return True
        if node == "thin_surface":
            s.L.append(f"{outv}.bsdf = {bsdf_resp('front_bsdf')} + {bsdf_resp('back_bsdf')}; "
                       f"{outv}.edf = {g('front_edf')} + {g('back_edf')}; {outv}.opacity = {g('opacity')};"); return True
        if node == "volume":
            s.L.append(f"{outv}.vdf = {g('vdf')};"); return True
        if node == "displacement":
            s.L.append(f"{outv}.offset = {g('displacement')}; {outv}.scale = {g('scale')};"); return True
        if node == "light":
            s.L.append(f"{outv}.intensity = {g('edf')} * {g('intensity')} * pow(2.0, {g('exposure')}); "
                       f"{outv}.direction = vector(0, 0, -1);"); return True
        if node == "surfacematerial":
            s.L.append(f"{outv} = {g('surfaceshader')};"); return True
        if node == "volumematerial":
            s.L.append(f"{outv} = {g('volumeshader')};"); return True
        if node == "layer":
            if out_t == "BSDF" and s.lib.bsdf_is_struct:
                top, base = g("top"), g("base")
                s.L.append(f"{outv}.response = {top}.response + {base}.response * {top}.throughput; "
                           f"{outv}.throughput = {top}.throughput * {base}.throughput;")
            else:
                s.L.append(f"{outv} = {g('top')} + {g('base')};")
            return True
        if node == "absorption_vdf":
            s.L.append(f"{outv} = absorption();"); return True
        if node == "anisotropic_vdf":
            s.L.append(f"{outv} = henyey_greenstein({g('anisotropy')}) * {g('scattering')} + absorption() * {g('absorption')};"); return True
        if node in ("uniform_edf", "conical_edf", "measured_edf"):
            s.L.append(f"{outv} = emission() * {g('color')};"); return True

        if node in BIN_OPS:
            op = BIN_OPS[node]
            v1, t1 = iv["in1"]
            v2, t2 = iv["in2"]
            if out_t in MAT_TYPES and node in ("add", "subtract", "divide"):
                code = {"add": 0, "subtract": 1, "divide": 3}[node]
                if t1 in MAT_TYPES and t2 in MAT_TYPES:
                    s.L.append(f"{outv} = _mx_mop({v1}, {v2}, {code});")
                elif t1 in MAT_TYPES:
                    s.L.append(f"{outv} = _mx_mops({v1}, {v2}, {code}, 0);")
                else:
                    s.L.append(f"{outv} = _mx_mops({v2}, {v1}, {code}, 1);")
                return True
            if out_t == "surfaceshader" and node == "add":
                s.L.append(f"{outv}.bsdf = {v1}.bsdf + {v2}.bsdf;")
                s.L.append(f"{outv}.edf = {v1}.edf + {v2}.edf;")
                s.L.append(f"{outv}.opacity = clamp({v1}.opacity + {v2}.opacity, 0.0, 1.0);")
            elif out_t == "surfaceshader" and node == "multiply":
                sv, fv = (v1, v2) if t1 == "surfaceshader" else (v2, v1)
                s.L.append(f"{outv}.bsdf = {sv}.bsdf * {fv};")
                s.L.append(f"{outv}.edf = {sv}.edf * {fv};")
                s.L.append(f"{outv}.opacity = {sv}.opacity * {fv};")
            else:
                s._emit_field_op(outv, out_t, lambda f: f"({s._fld(v1, t1, f)} {op} {s._fld(v2, t2, f)})")
            return True

        if node == "modulo":
            v1, t1 = iv["in1"]
            v2, t2 = iv["in2"]
            if out_t == "integer":
                s.L.append(f"{outv} = ({v2} != 0) ? ({v1} % {v2}) : 0;")
            else:
                s._emit_field_op(outv, out_t, lambda f: f"mod({s._fld(v1, t1, f)}, {s._fld(v2, t2, f)})")
            return True

        if node in UNARY_FUNCS:
            fn = UNARY_FUNCS[node]
            v1, t1 = iv["in"]
            s._emit_field_op(outv, out_t, lambda f: f"{fn}({s._fld(v1, t1, f)})")
            return True

        if node in BIN_FUNCS:
            fn = BIN_FUNCS[node]
            keys = list(iv.keys())
            k1 = "iny" if "iny" in iv else ("in1" if "in1" in iv else keys[0])
            k2 = "inx" if "inx" in iv else ("in2" if "in2" in iv else keys[1])
            v1, t1 = iv[k1]
            v2, t2 = iv[k2]
            s._emit_field_op(outv, out_t, lambda f: f"{fn}({s._fld(v1, t1, f)}, {s._fld(v2, t2, f)})")
            return True

        if node == "invert":
            v1, t1 = iv["in"]
            va, ta = iv["amount"]
            s._emit_field_op(outv, out_t, lambda f: f"({s._fld(va, ta, f)} - {s._fld(v1, t1, f)})")
            return True

        if node == "clamp":
            v1, t1 = iv["in"]
            vl, tl = iv["low"]
            vh, th = iv["high"]
            s._emit_field_op(outv, out_t, lambda f: f"clamp({s._fld(v1, t1, f)}, {s._fld(vl, tl, f)}, {s._fld(vh, th, f)})")
            return True

        if node == "smoothstep":
            v1, t1 = iv["in"]
            vl, tl = iv["low"]
            vh, th = iv["high"]
            s._emit_field_op(outv, out_t, lambda f: f"smoothstep({s._fld(vl, tl, f)}, {s._fld(vh, th, f)}, {s._fld(v1, t1, f)})")
            return True

        if node == "mix":
            fg, tf = iv["fg"]
            bg, tb = iv["bg"]
            mx, tm = iv["mix"]
            if out_t == "surfaceshader":
                s.L.append(f"{outv}.bsdf = {bg}.bsdf * (1.0 - {mx}) + {fg}.bsdf * {mx};")
                s.L.append(f"{outv}.edf = {bg}.edf * (1.0 - {mx}) + {fg}.edf * {mx};")
                s.L.append(f"{outv}.opacity = mix({bg}.opacity, {fg}.opacity, {mx});")
            elif out_t == "BSDF" and s.lib.bsdf_is_struct:
                s.L.append(f"{outv}.response = {bg}.response * (1.0 - {mx}) + {fg}.response * {mx};")
                s.L.append(f"{outv}.throughput = mix({bg}.throughput, {fg}.throughput, {mx});")
            elif out_t == "displacementshader":
                s.L.append(f"{outv}.offset = mix({bg}.offset, {fg}.offset, {mx}); "
                           f"{outv}.scale = mix({bg}.scale, {fg}.scale, {mx});")
            elif out_t == "volumeshader":
                s.L.append(f"{outv}.vdf = {bg}.vdf * (1.0 - {mx}) + {fg}.vdf * {mx};")
            elif out_t in ("BSDF", "EDF", "VDF"):
                s.L.append(f"{outv} = {bg} * (1.0 - {mx}) + {fg} * {mx};")
            else:
                s._emit_field_op(outv, out_t, lambda f: f"mix({s._fld(bg, tb, f)}, {s._fld(fg, tf, f)}, {s._fld(mx, tm, f)})")
            return True

        if node == "normalize":
            v, t = iv["in"]
            if t == "vector2":
                l = f"_ln{s.uid()}"
                s.L.append(f"float {l} = hypot({v}.x, {v}.y);")
                s.L.append(f"{outv}.x = ({l} > 0.0) ? {v}.x / {l} : 0.0; {outv}.y = ({l} > 0.0) ? {v}.y / {l} : 0.0;")
            elif t == "vector4":
                l = f"_ln{s.uid()}"
                s.L.append(f"float {l} = sqrt({v}.x*{v}.x + {v}.y*{v}.y + {v}.z*{v}.z + {v}.w*{v}.w);")
                s.L.append(f"{outv}.x = ({l} > 0.0) ? {v}.x/{l} : 0.0; {outv}.y = ({l} > 0.0) ? {v}.y/{l} : 0.0; "
                           f"{outv}.z = ({l} > 0.0) ? {v}.z/{l} : 0.0; {outv}.w = ({l} > 0.0) ? {v}.w/{l} : 0.0;")
            else:
                s.L.append(f"{outv} = normalize({v});")
            return True

        if node == "magnitude":
            v, t = iv["in"]
            if t == "vector2": s.L.append(f"{outv} = hypot({v}.x, {v}.y);")
            elif t == "vector4": s.L.append(f"{outv} = sqrt({v}.x*{v}.x + {v}.y*{v}.y + {v}.z*{v}.z + {v}.w*{v}.w);")
            else: s.L.append(f"{outv} = length({v});")
            return True

        if node == "dotproduct":
            v1, t1 = iv["in1"]
            v2, _ = iv["in2"]
            if t1 == "vector2": s.L.append(f"{outv} = {v1}.x * {v2}.x + {v1}.y * {v2}.y;")
            elif t1 == "vector4": s.L.append(f"{outv} = {v1}.x*{v2}.x + {v1}.y*{v2}.y + {v1}.z*{v2}.z + {v1}.w*{v2}.w;")
            else: s.L.append(f"{outv} = dot({v1}, {v2});")
            return True

        if node == "crossproduct":
            s.L.append(f"{outv} = cross({g('in1')}, {g('in2')});"); return True

        if node == "combine2":
            v1, t1 = iv["in1"]
            v2, _ = iv["in2"]
            if out_t == "vector2":
                s.L.append(f"{outv}.x = {v1}; {outv}.y = {v2};")
            elif out_t == "color4":
                s.L.append(f"{outv}.rgb = {v1}; {outv}.a = {v2};")
            elif out_t == "vector4" and t1 == "vector3":
                s.L.append(f"{outv}.x = {v1}[0]; {outv}.y = {v1}[1]; {outv}.z = {v1}[2]; {outv}.w = {v2};")
            elif out_t == "vector4" and t1 == "vector2":
                s.L.append(f"{outv}.x = {v1}.x; {outv}.y = {v1}.y; {outv}.z = {v2}.x; {outv}.w = {v2}.y;")
            elif out_t == "vector3" and t1 == "vector2":
                s.L.append(f"{outv} = vector({v1}.x, {v1}.y, {v2});")
            return True

        if node == "combine3":
            v1, t1 = iv["in1"]
            v2, _ = iv["in2"]
            v3 = g("in3") if "in3" in iv else "0.0"
            if t1 == "vector2":
                s.L.append(f"{outv} = vector({v1}.x, {v1}.y, {v2});")
            else:
                s.L.append(f"{outv} = {ot(out_t)}({v1}, {v2}, {v3});")
            return True

        if node == "combine4":
            v1, v2, v3, v4 = g("in1"), g("in2"), g("in3"), g("in4")
            if out_t == "color4":
                s.L.append(f"{outv}.rgb = color({v1}, {v2}, {v3}); {outv}.a = {v4};")
            else:
                s.L.append(f"{outv}.x = {v1}; {outv}.y = {v2}; {outv}.z = {v3}; {outv}.w = {v4};")
            return True

        if node == "separate2":
            v, _ = iv["in"]
            o = [x[0] for x in ov.values()]
            s.L.append(f"{o[0]} = {v}.x; {o[1]} = {v}.y;"); return True

        if node == "separate3":
            v, _ = iv["in"]
            o = [x[0] for x in ov.values()]
            s.L.append(f"{o[0]} = {v}[0]; {o[1]} = {v}[1]; {o[2]} = {v}[2];"); return True

        if node == "separate4":
            v, t = iv["in"]
            o = [x[0] for x in ov.values()]
            if t == "color4":
                s.L.append(f"{o[0]} = {v}.rgb[0]; {o[1]} = {v}.rgb[1]; {o[2]} = {v}.rgb[2]; {o[3]} = {v}.a;")
            else:
                s.L.append(f"{o[0]} = {v}.x; {o[1]} = {v}.y; {o[2]} = {v}.z; {o[3]} = {v}.w;")
            return True

        if node == "extract":
            v, t = iv["in"]
            idx = g("index")
            if t == "vector2":
                s.L.append(f"{outv} = ({idx} == 0) ? {v}.x : {v}.y;")
            elif t == "vector4":
                s.L.append(f"{outv} = ({idx} == 0) ? {v}.x : (({idx} == 1) ? {v}.y : (({idx} == 2) ? {v}.z : {v}.w));")
            elif t == "color4":
                c = f"_ec{s.uid()}"
                s.L.append(f"color {c} = {v}.rgb; {outv} = ({idx} == 3) ? {v}.a : {c}[clamp({idx}, 0, 2)];")
            else:
                s.L.append(f"{outv} = {v}[clamp({idx}, 0, 2)];")
            return True

        if node == "swizzle":
            s.ensure_swiz()
            v, t = iv["in"]
            ch = g("channels")
            arr = f"_sv{s.uid()}"
            s._to_vec4_arr(v, t, arr)
            if out_t == "float":
                s.L.append(f"{outv} = _mx_swiz({arr}, {ch}, 0);")
            elif out_t == "vector2":
                s.L.append(f"{outv}.x = _mx_swiz({arr}, {ch}, 0); {outv}.y = _mx_swiz({arr}, {ch}, 1);")
            elif out_t in ("color3", "vector3"):
                s.L.append(f"{outv} = {ot(out_t)}(_mx_swiz({arr}, {ch}, 0), _mx_swiz({arr}, {ch}, 1), _mx_swiz({arr}, {ch}, 2));")
            elif out_t == "vector4":
                s.L.append(f"{outv}.x = _mx_swiz({arr}, {ch}, 0); {outv}.y = _mx_swiz({arr}, {ch}, 1); "
                           f"{outv}.z = _mx_swiz({arr}, {ch}, 2); {outv}.w = _mx_swiz({arr}, {ch}, 3);")
            elif out_t == "color4":
                s.L.append(f"{outv}.rgb = color(_mx_swiz({arr}, {ch}, 0), _mx_swiz({arr}, {ch}, 1), _mx_swiz({arr}, {ch}, 2)); "
                           f"{outv}.a = _mx_swiz({arr}, {ch}, 3);")
            return True

        if node == "convert":
            v, t = iv["in"]
            cv = s.conv(v, t, out_t)
            if cv is not None:
                s.L.append(f"{outv} = {cv};")
            return cv is not None

        if node in ("ifgreater", "ifgreatereq", "ifequal"):
            op = {"ifgreater": ">", "ifgreatereq": ">=", "ifequal": "=="}[node]
            gd = lambda k, dflt: iv[k][0] if k in iv else dflt
            s.L.append(f"if ({g('value1')} {op} {g('value2')}) {outv} = {gd('in1', '1')}; else {outv} = {gd('in2', '0')};")
            return True

        if node == "switch":
            ins_in = sorted([(int(k[2:]), k) for k in iv if k.startswith("in") and k[2:].isdigit()])
            w = f"_sw{s.uid()}"
            s.L.append(f"int {w} = int({g('which')});")
            for idx, (_, k) in enumerate(ins_in):
                kw = "if" if idx == 0 else "else if"
                s.L.append(f"{kw} ({w} == {idx}) {outv} = {g(k)};")
            if ins_in:
                s.L.append(f"else {outv} = {g(ins_in[0][1])};")
            return True

        if node == "and":
            s.L.append(f"{outv} = ({g('in1')} && {g('in2')}) ? 1 : 0;"); return True
        if node == "or":
            s.L.append(f"{outv} = ({g('in1')} || {g('in2')}) ? 1 : 0;"); return True
        if node == "xor":
            s.L.append(f"{outv} = (({g('in1')} != 0) != ({g('in2')} != 0)) ? 1 : 0;"); return True
        if node == "not":
            s.L.append(f"{outv} = (!{g('in')}) ? 1 : 0;"); return True

        if node in ("position", "normal", "tangent", "bitangent", "viewdirection"):
            sp = g("space") if "space" in iv else '"object"'
            expr = {"position": "P", "normal": "N", "tangent": "normalize(dPdu)",
                    "bitangent": "normalize(cross(N, dPdu))", "viewdirection": "-I"}[node]
            if node in ("normal", "tangent", "bitangent", "viewdirection"):
                s.L.append(f'{outv} = ({sp} == "object" || {sp} == "model") ? normalize(vector(transform("common", "object", {expr}))) : {expr};')
            else:
                s.L.append(f'{outv} = ({sp} == "object" || {sp} == "model") ? vector(transform("common", "object", point({expr}))) : {expr};')
            return True

        if node == "texcoord":
            uv = f"_uv{s.uid()}"
            s.L.append(uv_fetch(uv))
            if out_t == "vector2":
                s.L.append(f"{outv}.x = {uv}[0]; {outv}.y = {uv}[1];")
            else:
                s.L.append(f"{outv} = {uv};")
            return True

        if node in ("geompropvalue", "geomcolor"):
            gp = g("geomprop") if "geomprop" in iv else '"geom:color"'
            dv = g("default") if "default" in iv else lit_default(out_t, s.lib.struct_types)
            if out_t == "vector2":
                tmp = f"_gp{s.uid()}"
                s.L.append(f"vector {tmp} = vector({dv}.x, {dv}.y, 0.0);")
                # a UV map (or any attribute) by its own name first; the active render UV map only for the usual
                # primvar names when no attribute of that name exists
                s.L.append(f"int {tmp}_ok = getattribute({gp}, {tmp});")
                s.L.append(f'if (!{tmp}_ok && ({gp} == "UV0" || {gp} == "st" || {gp} == "uv" || {gp} == "UV")) '
                           f'{{ {uv_fetch(tmp + "_m")} {tmp} = {tmp}_m; }}')
                s.L.append(f"{outv}.x = {tmp}[0]; {outv}.y = {tmp}[1];")
            elif out_t in ("vector4", "color4"):
                s.L.append(f"{outv} = {dv};")
            else:
                s.L.append(f"{outv} = {dv}; getattribute({gp}, {outv});")
            return True

        if node == "time":
            s.L.append(f'{outv} = 0.0; getattribute("globals:time", {outv});'); return True
        if node == "frame":
            s.L.append(f'{outv} = 0.0; getattribute("globals:frame", {outv});'); return True
        if node == "cameraposition":
            s.L.append(f'{outv} = vector(transform("camera", "world", point(0)));'); return True

        if node == "transpose":
            s.L.append(f"{outv} = transpose({g('in')});"); return True
        if node == "determinant":
            s.L.append(f"{outv} = determinant({g('in')});"); return True
        if node == "invertmatrix":
            s.L.append(f"{outv} = 1.0 / {g('in')};"); return True

        if node == "creatematrix":
            if "in4" in iv:
                v1, v2, v3, v4 = g("in1"), g("in2"), g("in3"), g("in4")
                if gt("in1") == "vector4":
                    s.L.append(f"{outv} = matrix({v1}.x,{v1}.y,{v1}.z,{v1}.w, {v2}.x,{v2}.y,{v2}.z,{v2}.w, "
                               f"{v3}.x,{v3}.y,{v3}.z,{v3}.w, {v4}.x,{v4}.y,{v4}.z,{v4}.w);")
                else:
                    s.L.append(f"{outv} = matrix({v1}[0],{v1}[1],{v1}[2],0.0, {v2}[0],{v2}[1],{v2}[2],0.0, "
                               f"{v3}[0],{v3}[1],{v3}[2],0.0, {v4}[0],{v4}[1],{v4}[2],1.0);")
            else:
                v1, v2, v3 = g("in1"), g("in2"), g("in3")
                if gt("in1") == "vector2":
                    s.L.append(f"{outv} = matrix({v1}.x,{v1}.y,0.0,0.0, {v2}.x,{v2}.y,0.0,0.0, "
                               f"{v3}.x,{v3}.y,1.0,0.0, 0.0,0.0,0.0,1.0);")
                else:
                    s.L.append(f"{outv} = matrix({v1}[0],{v1}[1],{v1}[2],0.0, {v2}[0],{v2}[1],{v2}[2],0.0, "
                               f"{v3}[0],{v3}[1],{v3}[2],0.0, 0.0,0.0,0.0,1.0);")
            return True

        if node == "transformpoint":
            s.L.append(f"{outv} = vector(transform({g('fromspace')}, {g('tospace')}, point({g('in')})));"); return True
        if node == "transformvector":
            s.L.append(f"{outv} = transform({g('fromspace')}, {g('tospace')}, {g('in')});"); return True
        if node == "transformnormal":
            s.L.append(f"{outv} = normalize(vector(transform({g('fromspace')}, {g('tospace')}, normal({g('in')}))));"); return True

        if node == "transformmatrix":
            v, t = iv["in"]
            m = g("mat")
            if t == "vector2":
                s.L.append(f"{outv}.x = {v}.x*{m}[0][0] + {v}.y*{m}[1][0] + {m}[2][0]; "
                           f"{outv}.y = {v}.x*{m}[0][1] + {v}.y*{m}[1][1] + {m}[2][1];")
            elif t == "vector4":
                s.L.append(f"{outv}.x = {v}.x*{m}[0][0] + {v}.y*{m}[1][0] + {v}.z*{m}[2][0] + {v}.w*{m}[3][0]; "
                           f"{outv}.y = {v}.x*{m}[0][1] + {v}.y*{m}[1][1] + {v}.z*{m}[2][1] + {v}.w*{m}[3][1]; "
                           f"{outv}.z = {v}.x*{m}[0][2] + {v}.y*{m}[1][2] + {v}.z*{m}[2][2] + {v}.w*{m}[3][2]; "
                           f"{outv}.w = {v}.x*{m}[0][3] + {v}.y*{m}[1][3] + {v}.z*{m}[2][3] + {v}.w*{m}[3][3];")
            elif gt("mat") == "matrix33":
                s.L.append(f"{outv} = transform({m}, {v});")
            else:
                s.L.append(f"{outv} = vector(transform({m}, point({v})));")
            return True

        return False

    def inst(s, nd, ins):
        """ins: input name -> (var, type). Returns output name -> (var, type)."""
        name = nd.get("name")
        P = f"n{s.uid()}"
        ov = {o: (f"{P}_{o}", _out_type(nd, t)) for o, t in nd_outputs(s.lib, nd)}
        for v, t in ov.values():
            s.decl(t, v, lit_default(t, s.lib.struct_types))
        iv = {}
        for i in nd_inputs(s.lib, nd):
            n, t = i.get("name"), i.get("type")
            v = s.conv(*ins[n], t) if ins.get(n) else None
            if v is None:
                if i.get("value") not in (None, ""):
                    v = s.decl(t, f"{P}_{n}", lit(t, i.get("value")))
                elif i.get("defaultgeomprop") == "UV0" and t == "vector2":
                    uv = f"_uv{s.uid()}"
                    s.L.append(uv_fetch(uv))
                    v = s.decl(t, f"{P}_{n}", None)
                    s.L.append(f"{v}.x = {uv}[0]; {v}.y = {uv}[1];")
                else:
                    init = GEOM.get(i.get("defaultgeomprop")) or lit_default(t, s.lib.struct_types)
                    v = s.decl(t, f"{P}_{n}", init)
            iv[n] = (v, t)
        # ND image nodes, two things done here instead of inside texture():
        #  * <UDIM>: Cycles does not expand the token in texture() file names, and GPU (OptiX) OSL has no runtime
        #    string functions or non-constant file names. So the node lists its tile files as constant params
        #    (_mtlx_udim_n / _mtlx_udim_t<k> = tile number / _mtlx_udim_f<k> = file) and the OSL picks the tile
        #    with integer compares and calls the image function once per tile (see the call emission below).
        #    _mtlx_udim_n is a constant instance value: 0 for ordinary files, so that whole branch is removed.
        #  * uaddressmode / vaddressmode are applied to a copy of texcoord (only outside 0..1, where the modes
        #    differ) so the viewport does not depend on texture() honouring swrap/twrap.
        # 'constant' stays with the library function (default colour outside 0..1).
        udim_tl = udim_res = None
        if name.startswith("ND_image_") and all(k in iv for k in ("texcoord", "uaddressmode", "vaddressmode")) \
                and iv["texcoord"][1] == "vector2":
            tc = iv["texcoord"][0]
            wc = f"_wc{s.uid()}"
            s.decl("vector2", wc)
            s.L.append(f"{wc}.x = {tc}.x; {wc}.y = {tc}.y;")
            wrap = []
            for axis, mode in (("x", iv["uaddressmode"][0]), ("y", iv["vaddressmode"][0])):
                a = f"_wa{s.uid()}"
                wrap.append(
                    f"float {a} = {tc}.{axis};\n"
                    f"        if ({a} < 0.0 || {a} > 1.0) {{\n"
                    f"            if ({mode} == \"periodic\") {{ {a} = {a} - floor({a}); }}\n"
                    f"            else if ({mode} == \"mirror\") {{ float {a}k = {a} - 2.0 * floor({a} * 0.5); "
                    f"{a} = ({a}k > 1.0) ? (2.0 - {a}k) : {a}k; }}\n"
                    f"            else if ({mode} == \"clamp\") {{ {a} = clamp({a}, 0.0, 1.0); }}\n"
                    f"        }}\n"
                    f"        {wc}.{axis} = {a};")
            if "file" in iv:
                udim_tl = f"_tl{s.uid()}"
                tu, tv = f"_tu{s.uid()}", f"_tv{s.uid()}"
                s.L.append(f"int {udim_tl} = -1;")
                s.L.append(
                    f"if (_mtlx_udim_n > 0) {{\n"
                    f"        int {tu} = (int)floor({tc}.x); int {tv} = (int)floor({tc}.y);\n"
                    f"        {wc}.x = {tc}.x - {tu}; {wc}.y = {tc}.y - {tv};\n"
                    f"        {udim_tl} = 1001 + {tu} + 10 * {tv};\n"
                    f"    }} else {{\n        " + "\n        ".join(wrap) + "\n    }")
            else:
                s.L.append("\n    ".join(wrap))
            iv["texcoord"] = (wc, "vector2")
        impl = s.lib.impl.get(name)
        if impl is None and re.search(r"_\d+_\d+$", name):  # version alias, e.g. normalmap_1_38
            impl = s.lib.impl.get(re.sub(r"_\d+_\d+$", "", name))
        if impl is None and name.startswith("ND_") and f"mx_{name[3:]}.osl" in s.lib.files:
            impl = {"file": f"mx_{name[3:]}.osl", "function": f"mx_{name[3:]}"}
        ng = s.lib.ngn.get(impl.get("nodegraph")) if impl is not None and impl.get("nodegraph") else s.lib.ng.get(name)
        allv = []
        takes_res = _impl_takes_texres(s.lib, impl)
        for k, (v, t) in iv.items():
            if t == "filename" and takes_res:
                res = f"_tr{s.uid()}"
                s.L.append(f'textureresource {res}; {res}.filename = {v}; {res}.colorspace = "";')
                allv.append(res)
                if udim_tl is not None:
                    udim_res = res
            else:
                allv.append(v)
        allv += [v for v, _ in ov.values()]
        node_cat = nd.get("node")
        if node_cat in ("surfacematerial", "volumematerial") and s.emit_shim(nd, iv, ov):
            s.rep.append(f"{name}: SHIM ({node_cat})")
        elif node_cat == "dielectric_bsdf" and s._inv_abbe_var is not None:
            s.ensure_dielectric_disp()
            arg = lambda k, dflt: iv[k][0] if k in iv else dflt
            outv = next(iter(ov.values()))[0]
            s.L.append(
                f"_mx_dielectric_bsdf_disp({arg('weight', '1.0')}, {arg('tint', 'color(1.0)')}, "
                f"{arg('ior', '1.5')}, {arg('roughness', '{0.05, 0.05}')}, "
                f"{arg('thinfilm_thickness', '0.0')}, {arg('thinfilm_ior', '1.5')}, "
                f"{arg('normal', 'N')}, {arg('tangent', 'normalize(dPdu)')}, "
                f"""{arg('distribution', '"ggx"')}, {arg('scatter_mode', '"R"')}, """
                f"{s._inv_abbe_var}, {outv});"
            )
            s.rep.append(f"{name}: dispersive dielectric_bsdf")
        elif node_cat == "geompropvalue" and ov and next(iter(ov.values()))[1] == "vector2" \
                and s.emit_shim(nd, iv, ov):
            # The library file asks Cycles for a float[2] attribute, which it does not return, so the value
            # always fell back to 'default'. The shim reads the UV map (st / UV0) or a named attribute.
            s.rep.append(f"{name}: SHIM (geompropvalue vector2)")
        elif impl is not None and impl.get("file"):
            s.add_source(impl.get("file"))
            call = f"{impl.get('function') or Path(impl.get('file')).stem}({', '.join(allv)});"
            if udim_tl is not None and udim_res is not None:
                # one call per tile, each with a constant file name; slots >= _mtlx_udim_n fold away
                parts = [
                    f"if (_mtlx_udim_n > {k} && {udim_tl} == _mtlx_udim_t{k}) "
                    f"{{ {udim_res}.filename = _mtlx_udim_f{k}; {call} }}"
                    for k in range(UDIM_MAX)]
                s.L.append(
                    "if (_mtlx_udim_n > 0) {\n    " + "\n    else ".join(parts) +
                    f"\n    else {{ {udim_res}.filename = \"\"; {call} }}\n}} else {{ {call} }}")
            else:
                s.L.append(call)
            s.rep.append(f"{name}: genosl source  {impl.get('file')}")
        elif ng is not None:
            s.rep.append(f"{name}: nodegraph  {ng.get('name')}")
            disp_var = s._emit_surface_dispersion(node_cat, iv)
            prev_disp = s._inv_abbe_var
            if disp_var is not None:
                s._inv_abbe_var = disp_var
            try:
                s.expand(ng, iv, ov)
            finally:
                s._inv_abbe_var = prev_disp
        elif s.emit_shim(nd, iv, ov):
            s.rep.append(f"{name}: SHIM ({nd.get('node')})")
        elif impl is not None and impl.get("sourcecode"):
            sc = impl.get("sourcecode")
            fn = impl.get("function")
            if fn:
                if sc not in s.seen:
                    s.seen.add(sc)
                    s.srcs.append(sc)
                s.L.append(f"{fn}({', '.join(allv)});")
            else:
                expr = sc
                for k, (v, _) in iv.items():
                    expr = expr.replace(f"{{{{{k}}}}}", v)
                outv = next(iter(ov.values()))[0]
                s.L.append(f"{outv} = {expr};")
            s.rep.append(f"{name}: genosl inline")
        else:
            s.rep.append(f"{name}: !! NO genosl implementation")
        return ov

    def expand(s, ng, iv, ov):
        byname = {e.get("name"): e for e in ng if e.tag not in ("input", "output", "token", "backdrop")}
        done = {}

        def resolve(e):
            if e.get("nodename"):
                nm = e.get("nodename")
                if nm not in byname:
                    return None
                if nm not in done:
                    done[nm] = s.elem(byname[nm], resolve)
                o = done[nm]
                return o.get(e.get("output")) or next(iter(o.values()))
            if e.get("interfacename"):
                return iv.get(e.get("interfacename"))
            if e.get("value") is not None:
                t = e.get("type")
                l = lit(t, e.get("value"))
                return (s.decl(t, f"k{s.uid()}", l), t) if l else None

        for o in ng.findall("output"):
            r = resolve(o)
            if r and o.get("name") in ov:
                outv, outt = ov[o.get("name")]
                cv = s.conv(r[0], r[1], outt)
                if cv is not None:
                    s.L.append(f"{outv} = {cv};")

    def elem(s, e, resolve):
        nd = s.pick(e)
        if nd is None:
            s.rep.append(f"!! no nodedef for <{e.tag} type={e.get('type')}>")
            t = e.get("type") or "float"
            return {"out": (s.decl(t, f"x{s.uid()}", lit_default(t, s.lib.struct_types)), t)}
        return s.inst(nd, {i.get("name"): resolve(i) for i in e.findall("input")})

    def top(s, nd, spec):
        have = {i.get("name"): i.get("type") for i in nd_inputs(s.lib, nd)}
        ins = {}
        for k, v in spec.items():
            if k not in have:
                s.rep.append(f"   (skipped: {nd.get('name')} has no input '{k}')")
                continue
            ins[k] = v if isinstance(v, tuple) else (s.decl(have[k], f"k{s.uid()}", lit(have[k], v)), have[k])
        return s.inst(nd, ins)
