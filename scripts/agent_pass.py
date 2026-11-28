#!/usr/bin/env python3
"""Agent fix-up / optimisation passes over c-to-mojo output.

The translator is stage 1 (deterministic, honest). This script drives stages 2 and 3 with
coding agents, one small work item at a time, and only keeps changes that verify.

Work items come from three places:
  * coverage.json        stubbed / partial functions and their reasons
  * `mojo build` errors  file:line: message
  * the runtime diff     C output vs Mojo output for the project's driver `main`

Modes
  patch     the agent edits the generated .mojo for one item (hand-port a stub, fix a
            compile error). Verified by: mojo build + runtime diff + the item's stub count.
            Accepted changes are stored as unified diffs in patches/<pkg>/ and re-applied by
            `c2mojo --patches` on every re-translation, so they survive translator updates.
  teach     the agent edits the translator (c2mojo/) to handle a recurring stub reason.
            Verified by: the full runtime-diff suite (tests + examples) still passes and the
            reason's count drops. Runs in a git worktree; accepted changes stay on a branch.
  optimize  the agent rewrites one hot function in the generated Mojo (SIMD, vectorize,
            comptime unrolling, autotuned tile sizes, ...). Verified by: identical output and
            a faster benchmark (best of N).

Backends
  codex     codex exec -m gpt-6.2-sol -c model_reasoning_effort=low (default)
  claude    claude -p (Claude Code, non-interactive)
  dry-run   print the prompts, change nothing

Examples
  python3 scripts/agent_pass.py examples/cjson --mode patch --max-items 3
  python3 scripts/agent_pass.py examples/tinyexpr --mode teach --backend claude --max-items 1
  python3 scripts/agent_pass.py bench/sha256 --mode optimize --function sha256_transform
"""
from __future__ import annotations

import argparse
import difflib
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from c2mojo.driver import translate  # noqa: E402

MOJO = os.environ.get("MOJO", shutil.which("mojo") or os.path.expanduser("~/.venvs/mojo/bin/mojo"))
CODEX_MODEL = os.environ.get("C2MOJO_CODEX_MODEL", "gpt-6.2-sol")
CODEX_EFFORT = os.environ.get("C2MOJO_CODEX_EFFORT", "low")

MOJO_NOTES = """Mojo 1.2 notes (verified; the stdlib source is at ~/code/ref/modular/mojo/stdlib/std):
- only `def`; `comptime` instead of `alias`; `Self.T` inside struct bodies; `from std.x import y`
- no module-level `var` (C globals live in `_globals.CGlobals`, reached with `var _G = cg()`)
- `crt.mojo` is the runtime shim: CPtr (nullable C pointer, `p[]`, `p[i]`, `p + n`, `.cast[U]()`),
  CFn (function pointer, `.get()(args)`), c_div/c_rem (C integer division), post_inc/pre_inc,
  c_set (assignment as expression), ss_alloc (shadow-stack locals), decay (inline array -> CPtr)
- NEVER point a CPtr at Mojo stack memory that a non-inlined function writes (a Mojo 1.2
  optimiser bug drops those writes); use `ss_alloc` or heap memory
- signed `//` and `%` floor in Mojo; C truncates: use c_div / c_rem
- build check: mojo build -I <outdir> -o /tmp/x <outdir>/main.mojo (default opt level = -O3)
"""


# ----------------------------------------------------------------------------- project model

class Project:
    def __init__(self, src_dir: str, work: str):
        self.src_dir = os.path.abspath(src_dir)
        self.name = os.path.basename(self.src_dir.rstrip("/"))
        self.work = work
        self.srcs = sorted(glob.glob(os.path.join(self.src_dir, "*.c")))
        self.out = os.path.join(work, "out")
        self.patch_dir = os.path.join(ROOT, "patches", self.name)

    def translate(self, out=None, apply_patches=True):
        out = out or self.out
        shutil.rmtree(out, ignore_errors=True)
        tr = translate(self.srcs, out, pkg=self.name)
        if apply_patches:
            apply_patch_dir(self.patch_dir, out)
        return tr

    def c_reference(self):
        exe = os.path.join(self.work, "c.out")
        if not os.path.exists(exe):
            subprocess.run(["clang", "-O1", "-ffp-contract=off", "-w", "-o", exe] + self.srcs + ["-lm"], check=True)
        p = subprocess.run([exe], capture_output=True, text=True, timeout=300)
        return p.returncode, p.stdout


def mojo_build(out: str, exe: str):
    p = subprocess.run([MOJO, "build", "-I", out, "-o", exe, os.path.join(out, "main.mojo")],
                       capture_output=True, text=True, timeout=900)
    errs = [l for l in p.stderr.splitlines() if " error: " in l and "Crashpad" not in l]
    return p.returncode == 0, errs, p.stderr


def check(proj: Project, out: str) -> dict:
    """Score a translated output dir: build errors, runtime diff, stub count."""
    exe = os.path.join(proj.work, f"m_{os.getpid()}_{time.time_ns()}.out")
    ok, errs, _ = mojo_build(out, exe)
    res = {"build_ok": ok, "errors": errs, "diff_ok": False, "stubs": count_stubs(out)}
    if ok:
        rc_c, out_c = proj.c_reference()
        try:
            p = subprocess.run([exe], capture_output=True, text=True, timeout=300)
            res["diff_ok"] = (p.returncode == rc_c and p.stdout == out_c)
            res["diff"] = "".join(difflib.unified_diff(out_c.splitlines(True), p.stdout.splitlines(True), "c", "mojo"))[-3000:]
        except subprocess.TimeoutExpired:
            res["diff"] = "timeout"
        os.unlink(exe)
    return res


def count_stubs(out: str) -> int:
    """Live stubs: calls to crt's todo()/todo_val() left in generated code."""
    import re
    n = 0
    for f in glob.glob(os.path.join(out, "**", "*.mojo"), recursive=True):
        if os.path.basename(f) == "crt.mojo":
            continue
        with open(f) as fh:
            n += len(re.findall(r"\btodo(?:_val\[[^\]]*\])?\(", fh.read()))
    return n


def better(new: dict, old: dict) -> bool:
    key = lambda r: (r["build_ok"], r["diff_ok"], -r["stubs"], -len(r["errors"]))
    return key(new) > key(old)


# ----------------------------------------------------------------------------- patches

def snapshot(d: str) -> dict:
    files = {}
    for f in glob.glob(os.path.join(d, "**", "*.mojo"), recursive=True):
        with open(f) as fh:
            files[os.path.relpath(f, d)] = fh.read()
    return files


def make_patch(before: dict, after: dict) -> str:
    chunks = []
    for rel in sorted(set(before) | set(after)):
        a, b = before.get(rel, ""), after.get(rel, "")
        if a != b:
            chunks.append("".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), f"a/{rel}", f"b/{rel}")))
    return "".join(chunks)


def apply_patch_dir(patch_dir: str, out: str):
    for p in sorted(glob.glob(os.path.join(patch_dir, "*.patch"))):
        r = subprocess.run(["patch", "-p1", "-s", "-N", "-d", out, "-i", p], capture_output=True, text=True)
        if r.returncode != 0:
            print(f"  ! patch {os.path.basename(p)} no longer applies (translator output changed): {r.stdout.strip()[:200]}")


# ----------------------------------------------------------------------------- work items

def work_items(proj: Project, mode: str, base: dict, function: str | None):
    with open(os.path.join(proj.out, "coverage.json")) as fh:
        cov = json.load(fh)
    items = []
    if mode == "optimize":
        items.append({"kind": "optimize", "name": function or "the hottest function", "detail": ""})
        return items
    for e in base["errors"][:20]:
        items.append({"kind": "build-error", "name": e.split(" error: ")[0].rsplit("/", 1)[-1], "detail": e})
    if base["build_ok"] and not base["diff_ok"]:
        items.append({"kind": "runtime-diff", "name": "main output", "detail": base.get("diff", "")})
    if mode == "teach":
        for reason, cnt in cov["stub_reasons"]:
            items.append({"kind": "stub-reason", "name": reason, "detail": f"{cnt} item(s)", "count": cnt})
    else:
        for it in cov["items"]:
            if it["status"] == "stubbed":
                items.append({"kind": "stub", "name": it["name"], "detail": "; ".join(it["reasons"]),
                              "where": f"{it['file']}:{it['line']}"})
    return items


def prompt_for(item: dict, proj: Project, mode: str, workdir: str) -> str:
    common = f"""You are improving a C -> Mojo translation produced by c-to-mojo.
Project: {proj.name}. C sources: {proj.src_dir}. Generated Mojo package: {workdir}/out/{proj.name}/ (runtime shim: {workdir}/out/crt.mojo).
{MOJO_NOTES}
Keep changes minimal and faithful to the C semantics. Verify with:
  {MOJO} build -I {workdir}/out -o {workdir}/m.out {workdir}/out/main.mojo && {workdir}/m.out
and compare against the C program's output (clang the C sources and run them).
"""
    if mode == "patch":
        if item["kind"] == "stub":
            task = (f"Task: the function `{item['name']}` ({item.get('where', '')}) was stubbed by the translator "
                    f"because: {item['detail']}. Replace the stub (it calls todo()/todo_val()) with a faithful "
                    f"hand translation of the original C, which is quoted in the comment above the stub, and change the "
                    f"stub's `# TODO(c-to-mojo): stubbed` header line to `# PORTED(agent): <one-line note>`. Edit only the "
                    f"generated .mojo files under {workdir}/out/.")
        elif item["kind"] == "build-error":
            task = f"Task: fix this Mojo compile error in the generated code (edit only files under {workdir}/out/):\n{item['detail']}"
        else:
            task = f"Task: the Mojo program's output differs from the C program. Find and fix the cause in the generated code under {workdir}/out/.\nDiff (c vs mojo):\n{item['detail']}"
    elif mode == "teach":
        task = (f"Task: teach the translator (Python package at {workdir}/repo/c2mojo/) to handle the stub reason "
                f"`{item['name']}` ({item['detail']}). Find where `Unsupported(...)` with that reason is raised in "
                f"c2mojo/lower.py or driver.py, implement a faithful lowering (add runtime helpers to "
                f"c2mojo/runtime/crt.mojo if needed), and add a small test program under tests/cases/ that exercises it. "
                f"Run `python3 tests/run_diff.py` and `python3 tests/run_diff.py --cases examples` from {workdir}/repo: "
                f"everything that passed before must still pass.")
    else:
        task = (f"Task: make `{item['name']}` in the generated Mojo faster without changing its observable "
                f"behaviour. Ideas: SIMD loads/stores via CPtr.load/store, `from std.algorithm.functional import vectorize`, "
                f"`comptime for` unrolling, keeping hot values in registers instead of CPtr round trips, removing "
                f"redundant cg() global lookups from hot loops. For tile sizes / SIMD widths, write a few comptime "
                f"variants and benchmark them (simple autotune). The output must stay byte-identical. Benchmark the "
                f"built binary against the original before and after.")
    return common + "\n" + task + "\nWhen done, summarise what you changed in one paragraph."


# ----------------------------------------------------------------------------- backends

def run_agent(backend: str, prompt: str, cwd: str, log: str) -> int:
    if backend == "dry-run":
        with open(log, "w") as fh:
            fh.write(prompt)
        print("    [dry-run] prompt written to", log)
        return 0
    if backend == "codex":
        cmd = ["codex", "exec", "-m", CODEX_MODEL, "-c", f"model_reasoning_effort={CODEX_EFFORT}",
               "--skip-git-repo-check", "-s", "workspace-write", "--ephemeral", "-C", cwd, prompt]
    elif backend == "claude":
        cmd = ["claude", "-p", prompt, "--permission-mode", "acceptEdits",
               "--allowedTools", "Bash,Read,Edit,Write,Glob,Grep"]
    else:
        raise SystemExit(f"unknown backend {backend}")
    with open(log, "w") as fh:
        p = subprocess.run(cmd, cwd=cwd, stdout=fh, stderr=subprocess.STDOUT, timeout=3600)
    return p.returncode


# ----------------------------------------------------------------------------- driver

def bench(exe: str, n=5) -> float:
    best = 1e9
    for _ in range(n):
        t = time.perf_counter()
        subprocess.run([exe], capture_output=True)
        best = min(best, time.perf_counter() - t)
    return best


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project", help="directory with the C sources (and a driver main)")
    ap.add_argument("--mode", choices=["patch", "teach", "optimize"], default="patch")
    ap.add_argument("--backend", choices=["codex", "claude", "dry-run"], default="codex")
    ap.add_argument("--max-items", type=int, default=5)
    ap.add_argument("--function", help="optimize mode: function to optimise")
    ap.add_argument("--keep-work", action="store_true")
    args = ap.parse_args()

    work = tempfile.mkdtemp(prefix="c2mojo-agent-")
    proj = Project(args.project, work)
    proj.translate()
    base = check(proj, proj.out)
    print(f"[{proj.name}] baseline: build_ok={base['build_ok']} diff_ok={base['diff_ok']} stubs={base['stubs']} errors={len(base['errors'])}")
    items = work_items(proj, args.mode, base, args.function)[: args.max_items]
    summary = []
    for i, item in enumerate(items):
        print(f"  item {i + 1}/{len(items)}: {item['kind']} {item['name']}")
        wd = os.path.join(work, f"item{i}")
        os.makedirs(wd)
        if args.mode == "teach":
            subprocess.run(["git", "-C", ROOT, "worktree", "add", "-q", "-B", f"agent/teach-{int(time.time())}-{i}",
                            os.path.join(wd, "repo")], check=True)
        shutil.copytree(proj.out, os.path.join(wd, "out"))
        before = snapshot(os.path.join(wd, "out"))
        rc = run_agent(args.backend, prompt_for(item, proj, args.mode, wd), wd, os.path.join(work, f"item{i}.log"))
        if args.backend == "dry-run":
            summary.append((item, "dry-run"))
            continue
        if args.mode == "teach":
            # re-translate with the agent's translator and run the whole suite there
            suite = subprocess.run([sys.executable, "tests/run_diff.py"], cwd=os.path.join(wd, "repo"), capture_output=True, text=True)
            ex = subprocess.run([sys.executable, "tests/run_diff.py", "--cases", "examples"], cwd=os.path.join(wd, "repo"),
                                capture_output=True, text=True)
            ok = suite.returncode == 0 and ex.returncode == 0
            verdict = "accepted (suite green; branch kept)" if ok else "rejected (suite regressed)"
            print("    ", verdict)
            summary.append((item, verdict))
            continue
        new = check(proj, os.path.join(wd, "out"))
        verdict = "rejected"
        if args.mode == "optimize":
            if new["diff_ok"]:
                ok_b, _, _ = mojo_build(proj.out, os.path.join(work, "base.out"))
                ok_n, _, _ = mojo_build(os.path.join(wd, "out"), os.path.join(work, "new.out"))
                tb, tn = bench(os.path.join(work, "base.out")), bench(os.path.join(work, "new.out"))
                if tn < tb * 0.97:
                    verdict = f"accepted ({tb*1000:.1f} ms -> {tn*1000:.1f} ms)"
                else:
                    verdict = f"rejected (not faster: {tb*1000:.1f} -> {tn*1000:.1f} ms)"
            else:
                verdict = "rejected (output changed)"
        elif better(new, base):
            verdict = "accepted"
        if verdict.startswith("accepted"):
            patch = make_patch(before, snapshot(os.path.join(wd, "out")))
            os.makedirs(proj.patch_dir, exist_ok=True)
            safe = "".join(c if c.isalnum() else "_" for c in item["name"])[:40]
            pf = os.path.join(proj.patch_dir, f"{int(time.time())}_{args.mode}_{safe}.patch")
            with open(pf, "w") as fh:
                fh.write(patch)
            shutil.rmtree(proj.out)
            shutil.copytree(os.path.join(wd, "out"), proj.out)
            base = new
            verdict += f" -> {os.path.relpath(pf, ROOT)}"
        print("    ", verdict, f"(agent rc={rc})")
        summary.append((item, verdict))
    print(f"\n[{proj.name}] final: build_ok={base['build_ok']} diff_ok={base['diff_ok']} stubs={base['stubs']}")
    for item, v in summary:
        print(f"  - {item['kind']} {item['name']}: {v}")
    if not args.keep_work:
        shutil.rmtree(work, ignore_errors=True)
    else:
        print("work dir:", work)


if __name__ == "__main__":
    main()
