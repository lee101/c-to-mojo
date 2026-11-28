#!/usr/bin/env python3
"""Runtime diff: compile each C test with clang and run it; translate it with c-to-mojo,
build with Mojo and run it; compare stdout and exit code.

    python3 tests/run_diff.py                 # all cases in tests/cases
    python3 tests/run_diff.py c03 c05         # cases whose name contains c03 or c05
    python3 tests/run_diff.py --keep          # keep build dirs under build/diff/
"""
import argparse
import glob
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from c2mojo.driver import translate  # noqa: E402

MOJO = os.environ.get("MOJO", shutil.which("mojo") or os.path.expanduser("~/.venvs/mojo/bin/mojo"))


def run(cmd, cwd=None, timeout=300):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def mojo_errors(stderr):
    lines = [l for l in stderr.splitlines() if "error:" in l and "Crashpad" not in l]
    return lines


def check_case(src, work, verbose=False, opt=None):
    name = os.path.splitext(os.path.basename(src))[0]
    d = os.path.join(work, name)
    os.makedirs(d, exist_ok=True)
    srcs = [src] if os.path.isfile(src) else sorted(glob.glob(os.path.join(src, "*.c")))
    exe_c = os.path.join(d, "c.out")
    rc, out, err = run(["clang", "-O1", "-ffp-contract=off", "-w", "-o", exe_c] + srcs + ["-lm"])
    if rc:
        return name, "C-BUILD", err[-500:]
    rc_c, out_c, _ = run([exe_c])
    out_dir = os.path.join(d, "mojo")
    shutil.rmtree(out_dir, ignore_errors=True)
    tr = translate(srcs, out_dir, pkg=name)
    stubs = tr.summary["totals"].get("stubbed", 0)
    exe_m = os.path.join(d, "m.out")
    rc, out, err = run([MOJO, "build"] + ([opt] if opt else []) + ["-I", out_dir, "-o", exe_m, os.path.join(out_dir, "main.mojo")], timeout=600)
    if rc:
        errs = mojo_errors(err)
        return name, "MOJO-BUILD", "\n".join(errs[:15]) if not verbose else err
    rc_m, out_m, err_m = run([exe_m])
    if rc_m == rc_c and out_m == out_c:
        return name, "PASS" + (f" ({stubs} stubs)" if stubs else ""), ""
    import difflib
    diff = "".join(difflib.unified_diff(out_c.splitlines(True), out_m.splitlines(True), "c", "mojo"))
    return name, "DIFF", f"exit c={rc_c} mojo={rc_m}\n{diff[-1500:]}\n{err_m[-500:]}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("filters", nargs="*")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("-v", action="store_true")
    ap.add_argument("--cases", default=os.path.join(ROOT, "tests", "cases"))
    args = ap.parse_args()
    cases = sorted(glob.glob(os.path.join(args.cases, "*.c")) + [p for p in glob.glob(os.path.join(args.cases, "*")) if os.path.isdir(p)])
    if args.filters:
        cases = [c for c in cases if any(f in os.path.basename(c) for f in args.filters)]
    work = os.path.join(ROOT, "build", "diff") if args.keep else tempfile.mkdtemp(prefix="c2mojo-diff-")
    os.makedirs(work, exist_ok=True)
    npass = 0
    rows = []
    for c in cases:
        name, status, detail = check_case(c, work, args.v)
        rows.append((name, status))
        print(f"{status:14s} {name}")
        if detail:
            print("    " + detail.replace("\n", "\n    "))
        npass += status.startswith("PASS")
    print(f"\n{npass}/{len(cases)} pass")
    with open(os.path.join(work, "summary.tsv"), "w") as fh:
        for r in rows:
            fh.write("\t".join(r) + "\n")
    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    sys.exit(0 if npass == len(cases) else 1)


if __name__ == "__main__":
    main()
