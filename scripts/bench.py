#!/usr/bin/env python3
"""Time translated Mojo against the original C (clang -O2) for each bench/ program.

    python3 scripts/bench.py            # all
    python3 scripts/bench.py sha256     # one
Prints a markdown table; a full run also writes bench/results.md.
"""
import glob
import os
import shutil
import statistics
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from c2mojo.driver import translate  # noqa: E402

MOJO = os.environ.get("MOJO", shutil.which("mojo") or os.path.expanduser("~/.venvs/mojo/bin/mojo"))


def best_of(cmd, n=5):
    ts, out = [], None
    for _ in range(n):
        t = time.perf_counter()
        p = subprocess.run(cmd, capture_output=True, text=True)
        ts.append(time.perf_counter() - t)
        out = p.stdout
    return min(ts), statistics.median(ts), out


def build(name, srcs, work, mojo_dir=None):
    subprocess.run(["clang", "-O2", "-w", "-o", f"{work}/c.out"] + srcs + ["-lm"], check=True)
    if mojo_dir is None:
        mojo_dir = f"{work}/mojo"
        translate(srcs, mojo_dir, pkg=name)
    subprocess.run([MOJO, "build", "-I", mojo_dir, "-o", f"{work}/m.out", f"{mojo_dir}/main.mojo"],
                   check=True, capture_output=True)


def main():
    names = sys.argv[1:]
    rows = []
    for d in sorted(glob.glob(os.path.join(ROOT, "bench", "*/"))):
        name = os.path.basename(d.rstrip("/"))
        if names and name not in names:
            continue
        work = os.path.join(ROOT, "build", "bench", name)
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        srcs = sorted(glob.glob(os.path.join(d, "*.c")))
        build(name, srcs, work)
        c_best, _, c_out = best_of([f"{work}/c.out"])
        m_best, _, m_out = best_of([f"{work}/m.out"])
        same = "yes" if c_out == m_out else "NO"
        rows.append((name, c_best * 1000, m_best * 1000, m_best / c_best, same))
        print(f"{name}: C {c_best*1000:.1f} ms, Mojo {m_best*1000:.1f} ms, ratio {m_best/c_best:.2f}, same output: {same}",
              flush=True)
    md = ["| program | C (clang -O2) | translated Mojo | Mojo / C | same output |",
          "| --- | ---: | ---: | ---: | --- |"]
    for r in rows:
        md.append(f"| {r[0]} | {r[1]:.1f} ms | {r[2]:.1f} ms | {r[3]:.2f}x | {r[4]} |")
    print("\n".join(md))
    if not names:
        with open(os.path.join(ROOT, "bench", "results.md"), "w") as fh:
            fh.write("\n".join(md) + "\n")


if __name__ == "__main__":
    main()
