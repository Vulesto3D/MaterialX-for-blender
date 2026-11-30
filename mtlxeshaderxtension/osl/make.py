"""osl/make"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from .families import get_lib
from .gen import Gen
from .mtlxlib import _split_py_nums, nd_inputs, nd_outputs, ot
from .params import CLOS, DEF, PLAIN, _build_param_meta, _enum_items, _float_range, _geom_expr, _gpu_safe_subsurface, alpha, pdefault, pname, py_alpha, pydefault, uv_fetch
from .prelude import _clamp_stmt, _out_type, build_prelude, fix_struct_ops


class _Params(list):
    """Socket list of a generated shader plus which sockets belong to which NodeDef input/output."""
    def __init__(self):
        super().__init__()
        self.inmap, self.outmap = {}, {}
        self.specs = []


def make_osl(lib, nd_name, gpu_safe="none"):
    """One MaterialX nodedef -> one self-contained OSL shader with Blender-compatible sockets."""
    nd = lib.nd[nd_name]
    category = nd.get("node") or ""
    g = Gen(lib)
    ng = lib.ng.get(nd_name)
    ng_defaults = {i.get("name"): i.get("value") for i in ng.findall("input")} if ng is not None else {}
    P, pre, ins, used = _Params(), [], {}, {"_mtlx_uv", "_mtlx_geom_mask", "_mtlx_udim_n"}
    cur = [None, None]  # ("in"|"out", NodeDef input/output name) being added
    geom_bit = [0]

    def _geom_conn(param_name):
        bit = 1 << geom_bit[0]
        geom_bit[0] += 1
        P.specs[-1]["geom_bit"] = bit
        return f"((_mtlx_geom_mask < 0) ? isconnected({param_name}) : ((_mtlx_geom_mask & {bit}) != 0))"

    def add(o, t, n, d, py_d=None, meta="", ui_label="",
            vrange=None, geom="", mtlx_type="", is_enum=False):
        P.append((o, t, n, d, py_d, meta, ui_label))
        used.add(n)
        if cur[0] is not None:
            (P.outmap if o else P.inmap).setdefault(cur[1], []).append(n)
        P.specs.append({
            "is_output": bool(o),
            "osl_type": t,
            "ident": n,
            "ui_label": ui_label,
            "default": py_d,
            "range": vrange,
            "geom": geom or "",
            "geom_bit": 0,
            "mtlx_name": cur[1] or n,
            "mtlx_type": mtlx_type or t,
            "is_enum": bool(is_enum),
        })

    for i in nd_inputs(lib, nd):
        n, t, dv, geom = i.get("name"), i.get("type"), i.get("value"), i.get("defaultgeomprop")
        cur[0], cur[1] = "in", n
        if dv in (None, "") and n in ng_defaults:
            dv = ng_defaults[n]
        if category == "standard_surface" and n == "base" and t == "float":
            dv = "1.0"
        p = pname(n, used)
        v = f"_mx_i_{p}"
        gexpr = _geom_expr(geom) if dv in (None, "") else None
        vrange = _float_range(category, i)
        enums = _enum_items(i) if t in ("integer", "string") else None
        meta_main, ui_main = _build_param_meta(t, i, category)

        if t in PLAIN:
            sock_range = vrange
            if t == "boolean":
                sock_range = (0, 1)
            elif t == "integer" and enums:
                vals = [val for val, _ in enums]
                sock_range = (min(vals), max(vals))
            add(0, ot(t), p, pdefault(t, dv, vrange, enums if t == "integer" else None) or DEF[t],
                pydefault(t, dv, vrange, enums if t == "integer" else None), meta_main, ui_main,
                vrange=sock_range,
                geom=(geom or "") if (t == "vector3" and gexpr) else "",
                mtlx_type=t,
                is_enum=bool(enums))
            clampv = None
            if t in ("float", "integer") and vrange is not None and not (t == "integer" and enums):
                if t == "integer":
                    lo_s = repr(float(vrange[0])) if vrange[0] is not None else "-1.0e9"
                    hi_s = repr(float(vrange[1])) if vrange[1] is not None else "1.0e9"
                else:
                    lo_s = repr(float(vrange[0])) if vrange[0] is not None else "-1.0e30"
                    hi_s = repr(float(vrange[1])) if vrange[1] is not None else "1.0e30"
                clampv = f"_mx_c_{p}"
                pre.append(_clamp_stmt(t, clampv, p, lo_s, hi_s))
            elif t == "integer" and enums:
                clampv = f"_mx_c_{p}"
                vals = [val for val, _ in enums]
                pre.append(_clamp_stmt("integer", clampv, p, repr(float(min(vals))), repr(float(max(vals)))))
            if t == "vector3" and gexpr and n == "position" and geom in ("Pobject", "Pworld"):
                # Same rule as the No OSL / export path: an empty position is driven by the mesh UV map and a
                # typed constant is an offset on top of it; a connected input is used as it is.
                conn = _geom_conn(p)
                pre.append(uv_fetch(f"_uv_{p}"))
                pre.append(f"vector {v} = {p}; if (!{conn}) {v} = _uv_{p} + {p};")
                ins[n] = (v, t)
            elif t == "vector3" and gexpr:
                conn = _geom_conn(p)
                pre.append(f"vector {v} = {p}; if (!{conn} && {p} == vector(0)) {v} = {gexpr};")
                ins[n] = (v, t)
            else:
                ins[n] = (clampv or p, t)
        elif t == "vector2":
            add(0, "vector", p, pdefault(t, dv) or "vector(0)", pydefault(t, dv) or (0.0, 0.0, 0.0),
                meta_main, ui_main, geom=(geom or "") if gexpr == "uv" else "", mtlx_type=t)
            if gexpr == "uv":
                conn = _geom_conn(p)
                pre.append(uv_fetch(f"_uvm_{p}"))
                pre.append(f"vector _uv_{p} = {p}; if (!{conn} && {p} == vector(0)) _uv_{p} = _uvm_{p};")
                pre.append(f"vector2 {v}; {v}.x = _uv_{p}[0]; {v}.y = _uv_{p}[1];")
            else:
                pre.append(f"vector2 {v}; {v}.x = {p}[0]; {v}.y = {p}[1];")
            ins[n] = (v, t)
        elif t == "vector4":
            meta_w, ui_w = _build_param_meta("float", i, category, "W")
            add(0, "vector", p, pdefault(t, dv) or "vector(0)", pydefault(t, dv) or (0.0, 0.0, 0.0), meta_main, ui_main, mtlx_type=t)
            add(0, "float", p + "_w", alpha(dv, "0.0"), py_alpha(dv, 0.0), meta_w, ui_w, mtlx_type="float")
            pre.append(f"vector4 {v}; {v}.x = {p}[0]; {v}.y = {p}[1]; {v}.z = {p}[2]; {v}.w = {p}_w;")
            ins[n] = (v, t)
        elif t == "color4":
            meta_a, ui_a = _build_param_meta("float", i, category, "Alpha", force_range=(0.0, 1.0))
            add(0, "color", p, pdefault(t, dv) or "color(0)", pydefault(t, dv) or (0.0, 0.0, 0.0, 1.0), meta_main, ui_main, mtlx_type=t)
            add(0, "float", p + "_a", alpha(dv, "1.0"), py_alpha(dv, 1.0), meta_a, ui_a, vrange=(0.0, 1.0), mtlx_type="float")
            pre.append(f"color4 {v}; {v}.rgb = {p}; {v}.a = {p}_a;")
            ins[n] = (v, t)
        elif t == "matrix33":
            mvals = _split_py_nums(dv, 9) if dv else [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
            for r in range(3):
                row = tuple(mvals[r * 3:(r + 1) * 3])
                meta_r, ui_r = _build_param_meta("vector3", i, category, f"Row {r}")
                add(0, "vector", f"{p}_row{r}", f"vector({row[0]!r}, {row[1]!r}, {row[2]!r})", row, meta_r, ui_r, mtlx_type=t)
            pre.append(f"matrix {v} = matrix({p}_row0[0],{p}_row0[1],{p}_row0[2],0.0, "
                       f"{p}_row1[0],{p}_row1[1],{p}_row1[2],0.0, {p}_row2[0],{p}_row2[1],{p}_row2[2],0.0, 0.0,0.0,0.0,1.0);")
            ins[n] = (v, t)
        elif t == "matrix44":
            mvals = _split_py_nums(dv, 16) if dv else [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0]
            for r in range(4):
                row = mvals[r * 4:(r + 1) * 4]
                meta_r, ui_r = _build_param_meta("vector3", i, category, f"Row {r}")
                meta_rw, ui_rw = _build_param_meta("float", i, category, f"Row {r} W")
                add(0, "vector", f"{p}_row{r}", f"vector({row[0]!r}, {row[1]!r}, {row[2]!r})", tuple(row[:3]), meta_r, ui_r, mtlx_type=t)
                add(0, "float", f"{p}_row{r}_w", repr(row[3]), row[3], meta_rw, ui_rw, mtlx_type="float")
            pre.append(f"matrix {v} = matrix({p}_row0[0],{p}_row0[1],{p}_row0[2],{p}_row0_w, "
                       f"{p}_row1[0],{p}_row1[1],{p}_row1[2],{p}_row1_w, "
                       f"{p}_row2[0],{p}_row2[1],{p}_row2[2],{p}_row2_w, "
                       f"{p}_row3[0],{p}_row3[1],{p}_row3[2],{p}_row3_w);")
            ins[n] = (v, t)
        elif t in CLOS:
            add(0, "closure color", p, "0", None, meta_main, ui_main, mtlx_type=t)
            if t == "BSDF" and lib.bsdf_is_struct:
                pre.append(f"BSDF {v}; {v}.response = {p}; {v}.throughput = color(0);")
                ins[n] = (v, t)
            else:
                ins[n] = (p, t)
        elif t == "surfaceshader":
            add(0, "closure color", p, "0", None, meta_main, ui_main, mtlx_type=t)
            pre.append(f"surfaceshader {v}; {v}.bsdf = {p}; {v}.edf = 0; {v}.opacity = 1.0;")
            ins[n] = (v, t)
        elif t == "displacementshader":
            add(0, "vector", p, "vector(0)", (0.0, 0.0, 0.0), meta_main, ui_main, mtlx_type=t)
            pre.append(f"displacementshader {v}; {v}.offset = {p}; {v}.scale = 1.0;")
            ins[n] = (v, t)
        elif t == "volumeshader":
            add(0, "closure color", p, "0", None, meta_main, ui_main, mtlx_type=t)
            pre.append(f"volumeshader {v}; {v}.vdf = {p};")
            ins[n] = (v, t)
        elif t == "lightshader":
            add(0, "closure color", p, "0", None, meta_main, ui_main, mtlx_type=t)
            pre.append(f"lightshader {v}; {v}.intensity = {p}; {v}.direction = vector(0);")
            ins[n] = (v, t)
        else:
            g.rep.append(f"   (input {n}:{t} not exposed, default used)")

    ov = g.inst(nd, ins)
    post = []
    for on, t in nd_outputs(lib, nd):
        cur[0], cur[1] = "out", on
        t = _out_type(nd, t)
        var = ov[on][0]
        p = pname(on, used)
        if t in PLAIN:
            add(1, ot(t), p, DEF[t], mtlx_type=t)
            post.append(f"{p} = {var};")
        elif t == "vector2":
            add(1, "vector", p, "vector(0)", mtlx_type=t)
            post.append(f"{p} = vector({var}.x, {var}.y, 0.0);")
        elif t == "vector4":
            add(1, "vector", p, "vector(0)", mtlx_type=t)
            add(1, "float", p + "_w", "0.0", mtlx_type="float")
            post += [f"{p} = vector({var}.x, {var}.y, {var}.z);", f"{p}_w = {var}.w;"]
        elif t == "color4":
            add(1, "color", p, "color(0)", mtlx_type=t)
            add(1, "float", p + "_a", "1.0", mtlx_type="float")
            post += [f"{p} = {var}.rgb;", f"{p}_a = {var}.a;"]
        elif t == "matrix33":
            for r in range(3):
                add(1, "vector", f"{p}_row{r}", "vector(0)", mtlx_type=t)
                post.append(f"{p}_row{r} = vector({var}[{r}][0], {var}[{r}][1], {var}[{r}][2]);")
        elif t == "matrix44":
            for r in range(4):
                add(1, "vector", f"{p}_row{r}", "vector(0)", mtlx_type=t)
                add(1, "float", f"{p}_row{r}_w", "0.0", mtlx_type="float")
                post += [f"{p}_row{r} = vector({var}[{r}][0], {var}[{r}][1], {var}[{r}][2]);", f"{p}_row{r}_w = {var}[{r}][3];"]
        elif t in CLOS:
            add(1, "closure color", p, "0", mtlx_type=t)
            if t == "BSDF" and lib.bsdf_is_struct:
                post.append(f"{p} = {var}.response;")
            else:
                post.append(f"{p} = {var};")
        elif t in ("surfaceshader", "material"):
            add(1, "closure color", p, "0", mtlx_type=t)
            post.append(f"{p} = ({var}.bsdf + {var}.edf) * {var}.opacity + transparent() * (1.0 - {var}.opacity);")
        elif t == "displacementshader":
            add(1, "vector", p, "vector(0)", mtlx_type=t)
            post.append(f"{p} = {var}.offset * {var}.scale;")
        elif t == "volumeshader":
            add(1, "closure color", p, "0", mtlx_type=t)
            post.append(f"{p} = {var}.vdf;")
        elif t == "lightshader":
            add(1, "closure color", p, "0", mtlx_type=t)
            post.append(f"{p} = {var}.intensity;")
        else:
            g.rep.append(f"   (output {on}:{t} not exposed)")

    body_lines = pre + g.L + post
    body_blob = "\n".join(body_lines)
    shader_params = list(P)
    if "_mtlx_geom_mask" in body_blob:
        shader_params.append((0, "int", "_mtlx_geom_mask", "-1", -1, "", ""))
    if "_mtlx_udim_n" in body_blob:
        from .gen import UDIM_MAX
        shader_params.append((0, "int", "_mtlx_udim_n", "0", 0, "", ""))
        for k in range(UDIM_MAX):
            shader_params.append((0, "int", f"_mtlx_udim_t{k}", "-1", -1, "", ""))
            shader_params.append((0, "string", f"_mtlx_udim_f{k}", '""', "", "", ""))
    if "_mtlx_uv" in body_blob:
        shader_params.append((0, "vector", "_mtlx_uv", "vector(0)", (0.0, 0.0, 0.0), "", ""))
    g.resolve_headers(pre + post)
    shader = re.sub(r"[^A-Za-z0-9_]", "_", "mtlx_" + (nd_name[3:] if nd_name.startswith("ND_") else nd_name))
    plist = ",\n    ".join(f"{'output ' if o else ''}{t} {n} = {d}{meta}" for o, t, n, d, _, meta, _ in shader_params)
    body = "\n    ".join(body_lines)
    libs_txt = "\n".join(g.hdrs + g.srcs)
    if gpu_safe:
        libs_txt = _gpu_safe_subsurface(libs_txt, gpu_safe if isinstance(gpu_safe, str) else "none")
    prelude = build_prelude(libs_txt, lib)
    src = prelude + libs_txt + f"\n\nshader {shader}(\n    {plist})\n{{\n    {body}\n}}\n"
    return fix_struct_ops(src), g.rep, shader, P


def write_osl(nd_name, folder):
    """Convenience for scripts / CLI: write mtlx_<node>.osl into folder, return (path, report lines)."""
    src, rep, shader, _ = make_osl(get_lib(), nd_name)
    p = Path(folder)
    p.mkdir(parents=True, exist_ok=True)
    (p / (shader + ".osl")).write_text(src, encoding="utf-8")
    return p / (shader + ".osl"), rep
