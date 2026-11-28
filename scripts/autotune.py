#!/usr/bin/env python3
"""A simple autotuner for translated (or hand-optimised) Mojo.

Mojo 1.2 has no built-in autotuning, so this does it the obvious way: mark tunable
compile-time knobs in the Mojo source with a trailing comment listing candidates,

    comptime TILE = 16  # tune: 8, 16, 32, 64
    comptime SIMD_W = 4  # tune: 2, 4, 8, 16

then this script builds every combination, checks the program's output is unchanged
from the baseline, times each one (best of N), and rewrites the source with the fastest.

    python3 scripts/autotune.py out/ [--main out/main.mojo] [--runs 5] [--args ...] [--dry-run]

This is the tool the `optimize` agent pass is told to use after introducing knobs
(tile sizes, unroll factors, SIMD widths, block sizes).
"""
import argparse
import glob
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

MOJO = os.environ.get("MOJO", shutil.which("mojo") or os.path.expanduser("~/.venvs/mojo/bin/mojo"))
KNOB = re.compile(r"^(\s*comptime\s+(\w+)\s*(?::\s*[\w\[\], ]+)?=\s*)([^#\n]+?)(\s*#\s*tune:\s*(.+))$", re.M)


def find_knobs(root):
    knobs = []
    for f in sorted(glob.glob(os.path.join(root, "**", "*.mojo"), recursive=True)):
        with open(f) as fh:
            text = fh.read()
        for m in KNOB.finditer(text):
            cands = [c.strip() for c in m.group(5).split(",") if c.strip()]
            knobs.append((f, m.group(2), m.group(3).strip(), cands))
    return knobs


def apply(root_src, root_dst, knobs, values):
    shutil.rmtree(root_dst, ignore_errors=True)
    shutil.copytree(root_src, root_dst)
    for (f, name, _cur, _c), v in zip(knobs, values):
        g = os.path.join(root_dst, os.path.relpath(f, root_src))
        with open(g) as fh:
            text = fh.read()
        text = re.sub(rf"^(\s*comptime\s+{name}\s*(?::\s*[\w\[\], ]+)?=\s*)([^#\n]+?)(\s*#\s*tune:)",
                      lambda m: m.group(1) + v + m.group(3), text, flags=re.M)
        with open(g, "w") as fh:
            fh.write(text)


def build_and_time(root, main_rel, args, runs):
    exe = os.path.join(root, "_tune.out")
    p = subprocess.run([MOJO, "build", "-I", root, "-o", exe, os.path.join(root, main_rel)], capture_output=True, text=True)
    if p.returncode != 0:
        return None, None
    best, out = 1e9, None
    for _ in range(runs):
        t = time.perf_counter()
        r = subprocess.run([exe] + args, capture_output=True, text=True)
        best = min(best, time.perf_counter() - t)
        out = (r.returncode, r.stdout)
    return best, out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root", help="Mojo output dir (import root)")
    ap.add_argument("--main", default="main.mojo", help="entry file relative to root")
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--args", nargs=argparse.REMAINDER, default=[])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-check", action="store_true",
                    help="accept variants whose output differs (e.g. float reassociation from wider SIMD)")
    a = ap.parse_args()
    knobs = find_knobs(a.root)
    if not knobs:
        print("no `# tune:` knobs found")
        return 1
    for f, name, cur, cands in knobs:
        print(f"knob {name} = {cur}  candidates {cands}  ({os.path.relpath(f, a.root)})")
    combos = list(itertools.product(*[k[3] for k in knobs]))
    print(f"{len(combos)} combinations")
    if a.dry_run:
        return 0
    work = tempfile.mkdtemp(prefix="c2mojo-tune-")
    base_t, base_out = build_and_time(a.root, a.main, a.args, a.runs)
    if base_t is None:
        print("baseline does not build")
        return 1
    print(f"baseline {base_t * 1000:.2f} ms")
    best = (base_t, [k[2] for k in knobs])
    for vals in combos:
        d = os.path.join(work, "v")
        apply(a.root, d, knobs, vals)
        t, out = build_and_time(d, a.main, a.args, a.runs)
        same = a.no_check or out == base_out
        status = "build failed" if t is None else ("OUTPUT CHANGED" if not same else f"{t * 1000:.2f} ms")
        print(f"  {dict(zip([k[1] for k in knobs], vals))}: {status}")
        if t is not None and same and t < best[0]:
            best = (t, list(vals))
    print(f"best {dict(zip([k[1] for k in knobs], best[1]))} at {best[0] * 1000:.2f} ms (baseline {base_t * 1000:.2f} ms)")
    if best[1] != [k[2] for k in knobs]:
        apply(a.root, work + "/final", knobs, best[1])
        for f, *_ in knobs:
            shutil.copy(os.path.join(work, "final", os.path.relpath(f, a.root)), f)
        print("source updated with the fastest setting")
    shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
