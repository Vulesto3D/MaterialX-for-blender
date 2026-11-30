"""osl/batch"""
import hashlib, json, math, os, re, subprocess, tempfile, traceback, xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime
from pathlib import Path
import bpy
from .families import get_lib
from .make import make_osl
from .mtlxlib import BATCH_LOG_FILE, BATCH_LOG_NAME, OUT, lib_label, SHADER_OUTPUT_TYPES, nd_outputs, write_log
from .nodes import gpu_safe_for
from .prelude import _BATCH_PY, _bisect_osl_crash


class NODE_OT_mtlx_osl_generate_all(bpy.types.Operator):
    """Generate .osl files for all MaterialX nodes, optionally compile-test every shader, and write mtlx_osl_all.log"""
    bl_idname = "node.mtlx_osl_generate_all"
    bl_label = "Generate & Test All MaterialX OSL"

    _timer = None
    _proc = None
    _log_fh = None
    _items = []
    _results = {}
    _gen_errors = {}
    _missing_impls = {}
    _next_idx = 0
    _seen_prog_lines = 0
    _out_dir = None
    _manifest_path = None
    _prog_path = None
    _worker_log_path = None
    _scope = "ALL"

    def _redraw(self, context):
        for window in context.window_manager.windows:
            for area in window.screen.areas:
                area.tag_redraw()

    def _spawn_worker(self):
        self._log_fh = self._worker_log_path.open("a", encoding="utf-8")
        kw = {"stdout": self._log_fh, "stderr": subprocess.STDOUT}
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            kw["creationflags"] = subprocess.CREATE_NO_WINDOW
        self._proc = subprocess.Popen(
            [bpy.app.binary_path, "-b", "--factory-startup", "--python-expr", _BATCH_PY, "--",
             str(self._manifest_path), str(self._prog_path), str(self._next_idx)],
            **kw,
        )

    def _consume_progress(self):
        if not self._prog_path.exists():
            return None
        lines = self._prog_path.read_text(encoding="utf-8", errors="replace").splitlines()
        new_lines = lines[self._seen_prog_lines:]
        self._seen_prog_lines = len(lines)
        last_started = None
        for line in new_lines:
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("ev") == "start":
                last_started = (ev["idx"], ev["nd"])
            elif ev.get("ev") == "done":
                idx, nd_name, ok = ev["idx"], ev["nd"], bool(ev["ok"])
                self._results[nd_name] = ("OK", []) if ok else ("COMPILE_ERR", [])
                self._next_idx = max(self._next_idx, idx + 1)
                if last_started and last_started[0] == idx:
                    last_started = None
        if lines:
            try:
                tail = json.loads(lines[-1])
                if tail.get("ev") == "start" and tail["nd"] not in self._results:
                    return (tail["idx"], tail["nd"])
            except Exception:
                pass
        return last_started

    def _parse_worker_errors(self):
        if not self._worker_log_path.exists():
            return
        cur_nd = None
        buf = []
        for line in self._worker_log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("@@MTLX_BEGIN:"):
                cur_nd = line.split(":", 1)[1].strip()
                buf = []
            elif line.startswith("@@MTLX_END:"):
                parts = line.split(":", 2)
                nd_name = parts[1].strip() if len(parts) > 1 else cur_nd
                if nd_name and nd_name in self._results and self._results[nd_name][0] == "COMPILE_ERR":
                    errs = [l for l in buf if "error:" in l.lower() or "warning:" in l.lower()]
                    self._results[nd_name] = ("COMPILE_ERR", errs[:12])
                cur_nd = None
                buf = []
            elif cur_nd is not None:
                buf.append(line)

    def _write_summary(self, context, cancelled=False):
        self._parse_worker_errors()
        ok_list = [n for n, (st, _) in self._results.items() if st == "OK"]
        err_list = [(n, errs) for n, (st, errs) in self._results.items() if st == "COMPILE_ERR"]
        crash_list = [(n, errs) for n, (st, errs) in self._results.items() if st == "CRASH"]
        total_tested = len(self._items)
        lines = [
            f"=== MaterialX OSL Batch Report ({datetime.now():%Y-%m-%d %H:%M:%S}) ===",
            f"Scope: {self._scope} | Output dir: {self._out_dir}",
            f"Library: {lib_label()}",
            f"Summary: total={total_tested + len(self._gen_errors)}, generated={total_tested}, "
            f"gen_errors={len(self._gen_errors)}, ok={len(ok_list)}, "
            f"compile_errors={len(err_list)}, oslcomp_crashes={len(crash_list)}, "
            f"missing_subnodes={len(self._missing_impls)}" + (" [CANCELLED]" if cancelled else ""),
            "",
        ]
        if self._gen_errors:
            lines.append("--- Generation Errors ---")
            for n, msg in sorted(self._gen_errors.items()):
                lines.append(f"  {n}: {msg}")
            lines.append("")
        if crash_list:
            lines.append("--- OSL Compiler Crashes ---")
            for n, info in sorted(crash_list):
                lines.append(f"  [CRASH] {n}")
                lines.extend(info)
            lines.append("")
        if err_list:
            lines.append("--- OSL Compile Errors ---")
            for n, errs in sorted(err_list):
                lines.append(f"  [ERR] {n}")
                for e in errs:
                    lines.append("    " + e)
            lines.append("")
        if self._missing_impls:
            lines.append("--- Missing Sub-Node OSL Implementations (!!) ---")
            for n, reps in sorted(self._missing_impls.items()):
                lines.append(f"  {n}: {'; '.join(reps)}")
            lines.append("")
        lines.append("--- All Nodes Status ---")
        for n, osl_path in self._items:
            st, _ = self._results.get(n, ("NOT_TESTED", []))
            lines.append(f"  [{st}] {n} -> {Path(osl_path).name}")

        write_log(lines + ["", "--- Generation detail (per node) ---"] + self._gen_detail,
                  reset=True, sync_blend=True, log_name=BATCH_LOG_NAME, log_file=BATCH_LOG_FILE)
        status = (f"OK:{len(ok_list)} Err:{len(err_list)} Crash:{len(crash_list)} "
                  f"GenErr:{len(self._gen_errors)} / {total_tested + len(self._gen_errors)}")
        if cancelled:
            status += " (cancelled)"
        context.scene.mtlx_osl_props.status = status
        write_log([f"\n--- {datetime.now():%H:%M:%S} | BATCH {self._scope}: {status} (see {BATCH_LOG_NAME}) ---"],
                  sync_blend=True)
        return status

    def _flush_live_log(self):
        """Append each newly finished node to the batch log (file and Text datablock) while the run goes."""
        new = [n for n in self._results if n not in self._logged]
        if not new:
            return
        lines = []
        for n in new:
            self._logged.add(n)
            lines.append(f"  [{self._results[n][0]}] {n}")
        write_log(lines, sync_blend=True, log_name=BATCH_LOG_NAME, log_file=BATCH_LOG_FILE)

    def _cleanup(self, context):
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None
        context.window_manager.progress_end()

    def execute(self, context):
        return self.invoke(context, None)

    def invoke(self, context, event):
        props = context.scene.mtlx_osl_props
        lib = get_lib()
        self._scope = props.scope
        out_dir = Path(bpy.path.abspath(props.output_dir or str(OUT / "all_osl")))
        out_dir.mkdir(parents=True, exist_ok=True)
        self._out_dir = out_dir
        self._items = []
        self._results = {}
        self._gen_errors = {}
        self._missing_impls = {}
        self._next_idx = 0
        self._seen_prog_lines = 0
        self._logged = set()
        self._gen_detail = []

        for n, nd in sorted(lib.nd.items()):
            outs = {t for _, t in nd_outputs(lib, nd)}
            if self._scope == "SHADERS" and not (outs & SHADER_OUTPUT_TYPES):
                continue
            try:
                src, rep, shader, _ = make_osl(lib, n, gpu_safe_for(context))
                p = out_dir / (shader + ".osl")
                p.write_text(src, encoding="utf-8")
                self._items.append((n, str(p)))
                miss = sorted({r.strip() for r in rep if "!!" in r})
                if miss:
                    self._missing_impls[n] = miss
                self._gen_detail.append(f"  [GEN] {n} -> {p.name}: " + " | ".join(sorted({r.strip() for r in rep}))[:600])
            except Exception as e:
                self._gen_errors[n] = str(e)

        write_log([f"=== MaterialX OSL batch ({datetime.now():%Y-%m-%d %H:%M:%S}) scope={self._scope} ===",
                   f"Library: {lib_label()}", f"Output: {out_dir}",
                   f"Generated {len(self._items)} nodes, generation errors {len(self._gen_errors)}"]
                  + [f"  [GEN_ERR] {n}: {m}" for n, m in sorted(self._gen_errors.items())],
                  reset=True, sync_blend=True, log_name=BATCH_LOG_NAME, log_file=BATCH_LOG_FILE)
        if not props.compile_test or not self._items:
            for n, _ in self._items:
                self._results[n] = ("GENERATED", [])
            status = (f"Generated {len(self._items)} .osl files "
                      f"(GenErr:{len(self._gen_errors)}) in {out_dir}")
            write_log([
                f"=== MaterialX OSL Batch Generation ({datetime.now():%Y-%m-%d %H:%M:%S}) ===",
                status,
                *[f"  [GEN_ERR] {n}: {m}" for n, m in sorted(self._gen_errors.items())],
                *[f"  [MISSING_IMPL] {n}: {'; '.join(r)}" for n, r in sorted(self._missing_impls.items())],
                *[f"  [GENERATED] {n} -> {Path(p).name}" for n, p in self._items],
            ], reset=True, sync_blend=True, log_name=BATCH_LOG_NAME, log_file=BATCH_LOG_FILE)
            props.status = status
            self.report({"INFO"}, status)
            return {"FINISHED"}

        OUT.mkdir(parents=True, exist_ok=True)
        self._manifest_path = OUT / "_batch_manifest.json"
        self._prog_path = OUT / "_batch_progress.jsonl"
        self._worker_log_path = OUT / "_batch_worker.log"
        self._manifest_path.write_text(json.dumps(self._items), encoding="utf-8")
        self._prog_path.write_text("", encoding="utf-8")
        self._worker_log_path.write_text("", encoding="utf-8")

        props.status = f"Testing 0/{len(self._items)}..."
        context.window_manager.progress_begin(0, len(self._items))
        try:
            self._spawn_worker()
        except OSError as e:
            self.report({"ERROR"}, f"Cannot start OSL batch worker: {e}")
            context.window_manager.progress_end()
            return {"CANCELLED"}
        self._timer = context.window_manager.event_timer_add(0.15, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type == "ESC":
            if self._proc and self._proc.poll() is None:
                self._proc.kill()
            self._consume_progress()
            self._cleanup(context)
            status = self._write_summary(context, cancelled=True)
            self.report({"WARNING"}, f"Batch cancelled: {status}")
            self._redraw(context)
            return {"CANCELLED"}
        if event.type != "TIMER":
            return {"PASS_THROUGH"}

        pending = self._consume_progress()
        done_count = len(self._results)
        self._flush_live_log()
        total = len(self._items)
        cur_label = pending[1] if pending else (self._items[self._next_idx][0] if self._next_idx < total else "done")
        context.scene.mtlx_osl_props.status = f"Testing {done_count}/{total}: {cur_label}"
        context.window_manager.progress_update(done_count)
        self._redraw(context)

        if self._proc.poll() is None:
            return {"PASS_THROUGH"}

        if self._log_fh is not None:
            self._log_fh.close()
            self._log_fh = None
        rc = self._proc.returncode
        self._consume_progress()
        if self._next_idx < total:
            crash_idx = self._next_idx
            crash_nd, crash_path = self._items[crash_idx]
            info = [f"  returncode={rc}"]
            try:
                info.extend(_bisect_osl_crash(Path(crash_path).read_text(encoding="utf-8")))
            except Exception as e:
                info.append(f"  bisect failed: {e}")
            self._results[crash_nd] = ("CRASH", info)
            self._next_idx = crash_idx + 1
            if self._next_idx < total:
                try:
                    self._spawn_worker()
                    return {"PASS_THROUGH"}
                except OSError as e:
                    self._cleanup(context)
                    self.report({"ERROR"}, f"Failed restarting batch worker: {e}")
                    return {"CANCELLED"}

        self._cleanup(context)
        status = self._write_summary(context, cancelled=False)
        self.report({"INFO"}, f"Batch finished: {status} (see {BATCH_LOG_NAME})")
        self._redraw(context)
        return {"FINISHED"}


class NODE_OT_mtlx_osl_open_log(bpy.types.Operator):
    """Open the MaterialX OSL batch debug log in a Text Editor area if available"""
    bl_idname = "node.mtlx_osl_open_log"
    bl_label = "Sync / Show Batch Log"

    def execute(self, context):
        if BATCH_LOG_FILE.exists():
            txt = bpy.data.texts.get(BATCH_LOG_NAME) or bpy.data.texts.new(BATCH_LOG_NAME)
            txt.clear()
            txt.write(BATCH_LOG_FILE.read_text(encoding="utf-8", errors="replace"))
            for area in context.screen.areas:
                if area.type == "TEXT_EDITOR":
                    area.spaces.active.text = txt
                    break
            self.report({"INFO"}, f"Synced {BATCH_LOG_NAME} ({BATCH_LOG_FILE})")
        else:
            self.report({"WARNING"}, f"No batch log yet at {BATCH_LOG_FILE}")
        return {"FINISHED"}
